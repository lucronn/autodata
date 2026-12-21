package main

import (
	"bytes"
	"compress/gzip"
	"container/list"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"sync"
	"time"
)

const (
	catalogImageCacheBytes   = 32 << 20
	catalogImageCacheEntries = 256
	catalogImageCacheTTL     = 5 * time.Minute
)

// Cache only the immutable payload. Every request must establish its own
// grant, current asset membership and diagram metadata before consulting it.
type catalogImageCache struct {
	mu       sync.Mutex
	entries  map[string]*list.Element
	loading  map[catalogImageRequest]chan struct{}
	recent   list.List
	size     int
	capacity int
}

type catalogImageRequest struct {
	key     string
	diagram catalogDiagram
}

type cachedCatalogImage struct {
	key     string
	diagram catalogDiagram
	body    []byte
	gzip    []byte
	media   string
	expires time.Time
}

func (entry cachedCatalogImage) size() int {
	return len(entry.body) + len(entry.gzip)
}

func catalogObjectDigest(key string) string {
	return key[strings.LastIndexByte(key, '/')+1:]
}

func (c *catalogImageCache) remove(item *list.Element) {
	entry := c.recent.Remove(item).(cachedCatalogImage)
	delete(c.entries, catalogObjectDigest(entry.key))
	c.size -= entry.size()
}

func (c *catalogImageCache) get(key string, diagram catalogDiagram, now time.Time) cachedCatalogImage {
	if c == nil {
		return cachedCatalogImage{}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.getLocked(key, diagram, now)
}

func (c *catalogImageCache) getLocked(key string, diagram catalogDiagram, now time.Time) cachedCatalogImage {
	item := c.entries[catalogObjectDigest(key)]
	if item == nil {
		return cachedCatalogImage{}
	}
	entry := item.Value.(cachedCatalogImage)
	if !now.Before(entry.expires) {
		c.remove(item)
		return cachedCatalogImage{}
	}
	if entry.key != key || entry.diagram != diagram {
		return cachedCatalogImage{}
	}
	c.recent.MoveToFront(item)
	return entry
}

func (c *catalogImageCache) put(entry cachedCatalogImage) cachedCatalogImage {
	if c == nil || entry.size() > c.capacity {
		return entry
	}
	// Keep only the payload bytes, independent of the storage reader's buffer.
	entry.body = bytes.Clone(entry.body)
	entry.gzip = bytes.Clone(entry.gzip)
	digest := catalogObjectDigest(entry.key)
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil {
		c.entries = make(map[string]*list.Element)
	}
	if old := c.entries[digest]; old != nil {
		c.remove(old)
	}
	c.entries[digest] = c.recent.PushFront(entry)
	c.size += entry.size()
	for c.size > c.capacity || c.recent.Len() > catalogImageCacheEntries {
		c.remove(c.recent.Back())
	}
	return entry
}

// Returned bytes are immutable and may be passed directly to ResponseWriter.
func (c *catalogImageCache) read(ctx context.Context, reader catalogImageObjectReader, key string, diagram catalogDiagram) (cachedCatalogImage, error) {
	if err := ctx.Err(); err != nil {
		return cachedCatalogImage{}, err
	}
	if c == nil {
		return c.fetch(ctx, reader, key, diagram)
	}
	request := catalogImageRequest{key, diagram}
	c.mu.Lock()
	if entry := c.getLocked(key, diagram, time.Now()); entry.body != nil {
		c.mu.Unlock()
		return entry, nil
	}
	if pending := c.loading[request]; pending != nil {
		c.mu.Unlock()
		select {
		case <-ctx.Done():
			return cachedCatalogImage{}, ctx.Err()
		case <-pending:
		}
		if err := ctx.Err(); err != nil {
			return cachedCatalogImage{}, err
		}
		if entry := c.get(key, diagram, time.Now()); entry.body != nil {
			return entry, nil
		}
		// An unverified original or a failed request belongs only to its
		// caller. Read independently under this request's remaining budget.
		return c.fetch(ctx, reader, key, diagram)
	}
	if c.loading == nil {
		c.loading = make(map[catalogImageRequest]chan struct{})
	}
	pending := make(chan struct{})
	c.loading[request] = pending
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		delete(c.loading, request)
		close(pending)
		c.mu.Unlock()
	}()
	return c.fetch(ctx, reader, key, diagram)
}

func (c *catalogImageCache) fetch(ctx context.Context, reader catalogImageObjectReader, key string, diagram catalogDiagram) (cachedCatalogImage, error) {
	read := reader.ReadImage
	if store, ok := reader.(*minioCatalogImageReader); ok && diagram.Version != 0 {
		// The strict diagram check below validates the full XML document.
		// Avoid decoding large path attributes twice on a cold cache miss.
		read = store.readObject
	}
	body, media, err := read(ctx, key)
	if err := ctx.Err(); err != nil {
		return cachedCatalogImage{}, err
	}
	if err != nil {
		return cachedCatalogImage{}, err
	}
	media = strings.ToLower(strings.TrimSpace(strings.SplitN(media, ";", 2)[0]))
	if len(body) == 0 || len(body) > catalogImageMaxBytes {
		return cachedCatalogImage{}, ErrCatalogNotFound
	}
	entry := cachedCatalogImage{key: key, diagram: diagram, body: body, media: media}
	if diagram.Version == 0 {
		if !validCatalogImageMedia(body, media) {
			return cachedCatalogImage{}, ErrCatalogNotFound
		}
		if c == nil {
			return entry, nil
		}
	}
	hash := sha256.Sum256(body)
	verified := hex.EncodeToString(hash[:]) == catalogObjectDigest(key)
	if diagram.Version != 0 {
		if !verified || media != "image/svg+xml" || !validCatalogDiagram(body, diagram) {
			return cachedCatalogImage{}, ErrCatalogNotFound
		}
		// Encode once per validated diagram, outside the cache lock. Keep
		// identity bytes available for clients that decline compression.
		level := gzip.DefaultCompression
		// Large traces frequently arrive together when printing a wiring article.
		// Limit the deflate search so cold fills finish inside the diagram deadline.
		if diagram.Kind == "trace" && len(body) >= 1<<20 {
			level = 5
		}
		entry.gzip, _ = encodeWorkshopGzipLevel(body, level)
	}
	if err := ctx.Err(); err != nil {
		return cachedCatalogImage{}, err
	}
	// Older original objects can use a non-content-addressed key. They may
	// still be served under their existing authorization, but never cached.
	if verified {
		entry.expires = time.Now().Add(catalogImageCacheTTL)
		return c.put(entry), nil
	}
	return entry, nil
}
