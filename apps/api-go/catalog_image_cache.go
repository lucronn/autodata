package main

import (
	"bytes"
	"compress/gzip"
	"container/list"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"strings"
	"sync"
	"time"

	tracegzip "github.com/klauspost/compress/gzip"
)

const (
	catalogImageCacheBytes   = 32 << 20
	catalogImageCacheEntries = 256
	catalogImageCacheTTL     = 5 * time.Minute
	catalogLargeTraceBytes   = 1 << 20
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

// Large traces retain only the verified gzip stream. This metadata also
// identifies a particular fill when a reader must evict a damaged stream.
type compressedCatalogTrace struct {
	decodedSize int
	gzipHash    [sha256.Size]byte
}

type cachedCatalogImage struct {
	key     string
	diagram catalogDiagram
	body    []byte
	gzip    []byte
	compact *compressedCatalogTrace
	media   string
	expires time.Time
}

func (entry cachedCatalogImage) size() int {
	return len(entry.body) + len(entry.gzip)
}

func (entry cachedCatalogImage) present() bool {
	return entry.body != nil || entry.compact != nil
}

func (entry cachedCatalogImage) decodedSize() int {
	if entry.compact != nil {
		return entry.compact.decodedSize
	}
	return len(entry.body)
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
	if c == nil {
		return entry
	}
	digest := catalogObjectDigest(entry.key)
	compact := entry.diagram.Kind == "trace" && entry.diagram.SHA256 == digest &&
		len(entry.body) >= catalogLargeTraceBytes && len(entry.gzip) > 0
	if len(entry.gzip) > c.capacity || !compact && entry.size() > c.capacity {
		return entry
	}
	// The caller gets both representations, independent of the storage
	// reader's buffer. Only the compressed copy of a large trace stays resident.
	entry.body = bytes.Clone(entry.body)
	entry.gzip = bytes.Clone(entry.gzip)
	stored := entry
	if compact {
		stored.compact = &compressedCatalogTrace{decodedSize: len(entry.body), gzipHash: sha256.Sum256(entry.gzip)}
		stored.body = nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil {
		c.entries = make(map[string]*list.Element)
	}
	if old := c.entries[digest]; old != nil {
		c.remove(old)
	}
	c.entries[digest] = c.recent.PushFront(stored)
	c.size += stored.size()
	for c.size > c.capacity || c.recent.Len() > catalogImageCacheEntries {
		c.remove(c.recent.Back())
	}
	return entry
}

// Verify the resident bytes before serving gzip or expanding them for one
// identity request. The original SVG was validated before compression.
func (entry *cachedCatalogImage) restoreTrace(acceptGzip bool) bool {
	size := entry.compact.decodedSize
	if size < catalogLargeTraceBytes || size > diagramMaxBytes || sha256.Sum256(entry.gzip) != entry.compact.gzipHash {
		return false
	}
	if acceptGzip {
		return true
	}
	input := bytes.NewReader(entry.gzip)
	stream, err := gzip.NewReader(input)
	if err != nil {
		return false
	}
	defer stream.Close()
	stream.Multistream(false)
	body := make([]byte, size)
	if _, err := io.ReadFull(stream, body); err != nil {
		return false
	}
	// Require the exact original size, a valid trailer and a single member.
	var extra [1]byte
	if n, err := stream.Read(extra[:]); n != 0 || err != io.EOF || input.Len() != 0 {
		return false
	}
	hash := sha256.Sum256(body)
	if hex.EncodeToString(hash[:]) != entry.diagram.SHA256 {
		return false
	}
	entry.body = body
	return true
}

func (c *catalogImageCache) discardTrace(entry cachedCatalogImage) {
	c.mu.Lock()
	defer c.mu.Unlock()
	item := c.entries[catalogObjectDigest(entry.key)]
	if item != nil && item.Value.(cachedCatalogImage).compact == entry.compact {
		c.remove(item)
	}
}

// Returned bytes are immutable and may be passed directly to ResponseWriter.
func (c *catalogImageCache) read(ctx context.Context, reader catalogImageObjectReader, key string, diagram catalogDiagram) (cachedCatalogImage, error) {
	return c.readForEncoding(ctx, reader, key, diagram, false)
}

func (c *catalogImageCache) readForEncoding(ctx context.Context, reader catalogImageObjectReader, key string, diagram catalogDiagram, acceptGzip bool) (cachedCatalogImage, error) {
	for {
		entry, err := c.load(ctx, reader, key, diagram)
		if err != nil || entry.compact == nil {
			return entry, err
		}
		valid := entry.restoreTrace(acceptGzip)
		if err := ctx.Err(); err != nil {
			return cachedCatalogImage{}, err
		}
		if valid {
			return entry, nil
		}
		// Retry a damaged entry through the ordinary shared load, using only
		// the time left in this request. A newer replacement must survive.
		c.discardTrace(entry)
	}
}

func (c *catalogImageCache) load(ctx context.Context, reader catalogImageObjectReader, key string, diagram catalogDiagram) (cachedCatalogImage, error) {
	if err := ctx.Err(); err != nil {
		return cachedCatalogImage{}, err
	}
	if c == nil {
		return c.fetch(ctx, reader, key, diagram)
	}
	request := catalogImageRequest{key, diagram}
	c.mu.Lock()
	if entry := c.getLocked(key, diagram, time.Now()); entry.present() {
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
		if entry := c.get(key, diagram, time.Now()); entry.present() {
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
		// Encode once per validated diagram, outside the cache lock.
		if diagram.Kind == "trace" && len(body) >= catalogLargeTraceBytes {
			entry.gzip = encodeLargeCatalogTrace(body)
		} else {
			entry.gzip, _ = encodeWorkshopGzip(body)
		}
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

// Wiring sheets arrive together on a cold print. Level 7 keeps their transfer
// size close to the standard encoder while leaving time for the storage read.
func encodeLargeCatalogTrace(body []byte) []byte {
	var encoded bytes.Buffer
	// Dense traces typically compress to about one fifth of the original.
	encoded.Grow(len(body) / 4)
	writer, err := tracegzip.NewWriterLevel(&encoded, 7)
	if err != nil {
		return nil
	}
	_, err = writer.Write(body)
	if closeErr := writer.Close(); err != nil || closeErr != nil || encoded.Len() >= len(body) {
		return nil
	}
	return encoded.Bytes()
}
