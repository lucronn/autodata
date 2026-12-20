package main

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

func TestCatalogImageCacheBoundsAndExpiry(t *testing.T) {
	cache := &catalogImageCache{capacity: 8}
	now := time.Unix(100, 0)
	put := func(key string, body []byte) {
		cache.put(cachedCatalogImage{
			key: key, body: body, media: "image/png", expires: now.Add(catalogImageCacheTTL),
		})
	}
	check := func(key, want string, at time.Time) {
		t.Helper()
		got := cache.get(key, catalogDiagram{}, at).body
		if string(got) != want {
			t.Fatalf("%s: got %q, want %q", key, got, want)
		}
	}
	payload := []byte("one")
	put("original/a", payload)
	payload[0] = 'x'
	put("original/b", []byte("two"))
	check("original/a", "one", now)
	put("original/c", []byte("tri"))
	check("original/b", "", now)
	check("original/a", "one", now)
	check("other/a", "", now)
	put("original/c", []byte("new"))
	if cache.size != 6 || cache.recent.Len() != 2 {
		t.Fatal("LRU replacement miscounted bytes or entries")
	}
	check("original/a", "", now.Add(catalogImageCacheTTL))
	check("original/c", "", now.Add(catalogImageCacheTTL))
	if cache.size != 0 || len(cache.entries) != 0 {
		t.Fatal("expired entries remained in the byte cache")
	}
	put("original/a", []byte("one"))
	cache.put(cachedCatalogImage{key: "vector/b", body: []byte("four"), gzip: []byte("zip"), expires: now.Add(catalogImageCacheTTL)})
	check("original/a", "", now)
	if cache.size != 7 || cache.recent.Len() != 1 {
		t.Fatal("gzip bytes escaped the cache budget")
	}
	check("vector/b", "", now.Add(catalogImageCacheTTL))
	if cache.size != 0 {
		t.Fatal("expired gzip bytes still counted")
	}
	cache.capacity = 1024
	for i := 0; i <= catalogImageCacheEntries; i++ {
		put(fmt.Sprint(i), []byte("x"))
	}
	check("0", "", now)
	if cache.recent.Len() != catalogImageCacheEntries {
		t.Fatal("small payloads exceeded the entry budget")
	}
}

func TestCatalogImageCacheConcurrentReads(t *testing.T) {
	cache := &catalogImageCache{capacity: 256}
	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Go(func() {
			key := fmt.Sprint(i % 4)
			for j := 0; j < 100; j++ {
				cache.put(cachedCatalogImage{key: key, body: []byte(key), expires: time.Now().Add(catalogImageCacheTTL)})
				body := cache.get(key, catalogDiagram{}, time.Now()).body
				if string(body) != key {
					t.Errorf("wrong cached bytes for %s", key)
					return
				}
			}
		})
	}
	wg.Wait()
	if cache.size != 4 || len(cache.entries) != 4 {
		t.Fatal("concurrent replacement corrupted cache accounting")
	}
}

func TestCatalogImageCacheRequiresValidatedContentAddress(t *testing.T) {
	s, _, _, reader, _, _ := paidMediaFixture()
	s.catalogImageCache = &catalogImageCache{capacity: 1024}
	ctx := context.Background()
	key := "procedure-images/" + paidCatalogSourceHash(string(reader.body))
	for i := 0; i < 2; i++ {
		entry, err := s.catalogImageCache.read(ctx, reader, key, catalogDiagram{})
		if err != nil || entry.media != "image/png" || entry.gzip != nil || string(entry.body) != string(reader.body) {
			t.Fatal("authorized image not returned", err)
		}
	}
	if reader.calls.Load() != 1 {
		t.Fatal("warm image reached storage")
	}
	stopped, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := s.catalogImageCache.read(stopped, reader, key, catalogDiagram{}); err == nil {
		t.Fatal("cancelled request read cached image")
	}
	legacy := "procedure-images/" + strings.Repeat("c", 64)
	for i := 0; i < 2; i++ {
		if _, err := s.catalogImageCache.read(ctx, reader, legacy, catalogDiagram{}); err != nil {
			t.Fatal("legacy original changed", err)
		}
	}
	if reader.calls.Load() != 3 || len(s.catalogImageCache.entries) != 1 {
		t.Fatal("unexpected caching of a digest mismatch")
	}
	reader.contentType = "image/jpeg"
	if _, err := s.catalogImageCache.read(ctx, reader, legacy, catalogDiagram{}); err == nil {
		t.Fatal("invalid image media admitted")
	}
}

type blockedImageReader struct {
	release chan struct{}
	calls   atomic.Int32
	body    []byte
	media   string
	err     error
}

func (r *blockedImageReader) ReadImage(context.Context, string) ([]byte, string, error) {
	r.calls.Add(1)
	<-r.release
	return r.body, r.media, r.err
}

func TestCatalogImageCacheColdDiagram(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		diagram := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16, SHA256: paidCatalogSourceHash(testTraceSVG)}
		key := "sources/" + diagram.SHA256[:16] + "/" + diagram.SHA256
		cache := &catalogImageCache{capacity: 1024}
		reader := &blockedImageReader{release: make(chan struct{}), body: []byte(testTraceSVG), media: "image/svg+xml"}
		images := make([]cachedCatalogImage, 12)
		for i := range images {
			go func() {
				entry, err := cache.read(context.Background(), reader, key, diagram)
				if err != nil || string(entry.body) != testTraceSVG || len(entry.gzip) == 0 {
					t.Errorf("diagram %d: invalid payload, err=%v", i, err)
				}
				images[i] = entry
			}()
		}
		synctest.Wait()
		close(reader.release)
		synctest.Wait()
		if reader.calls.Load() != 1 {
			t.Fatalf("cold diagram caused %d storage reads, want 1", reader.calls.Load())
		}
		for _, entry := range images {
			if len(entry.gzip) == 0 || &entry.gzip[0] != &images[0].gzip[0] || &entry.body[0] == &reader.body[0] {
				t.Fatal("readers must share the verified cache copy and its gzip encoding")
			}
		}
	})
}

func TestCatalogImageCacheWaiterDeadlineAndIdentity(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		cache := &catalogImageCache{capacity: 1024}
		diagram := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16, SHA256: paidCatalogSourceHash(testTraceSVG)}
		key := "sources/" + diagram.SHA256
		reader := &blockedImageReader{release: make(chan struct{}), body: []byte(testTraceSVG), media: "image/svg+xml"}
		start := func(cache *catalogImageCache, key string, diagram catalogDiagram) {
			go func() {
				entry, err := cache.read(context.Background(), reader, key, diagram)
				if err != nil || len(entry.body) == 0 || entry.key != key || entry.diagram != diagram {
					t.Errorf("wrong image for %s, diagram=%+v, err=%v", key, diagram, err)
				}
			}()
		}
		start(cache, key, diagram)
		synctest.Wait()
		start(cache, "different/"+diagram.SHA256, diagram)
		start(cache, key, catalogDiagram{})
		start(nil, key, diagram)
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		// The fake clock advances while every caller is blocked. A waiter
		// must be able to exit before the storage reader is released.
		entry, err := cache.read(ctx, reader, key, diagram)
		if !errors.Is(err, context.DeadlineExceeded) || entry.body != nil {
			t.Errorf("expired waiter got %d bytes, err=%v", len(entry.body), err)
		}
		if reader.calls.Load() != 4 {
			t.Errorf("distinct object keys, metadata and uncached reads must load independently, got %d reads", reader.calls.Load())
		}
		close(reader.release)
		synctest.Wait()
	})
}

func TestCatalogImageCacheWaiterRetriesUnshareableRead(t *testing.T) {
	_, _, _, original, _, _ := paidMediaFixture()
	key := "sources/" + paidCatalogSourceHash(string(original.body))
	unavailable := errors.New("storage unavailable")
	for _, tc := range []struct {
		name                string
		body                []byte
		media               string
		storageErr, wantErr error
	}{
		{"legacy digest mismatch", []byte(string(original.body) + "legacy"), "image/png", nil, nil},
		{"invalid media", original.body, "image/jpeg", nil, ErrCatalogNotFound},
		{"storage failure", nil, "", unavailable, unavailable},
		{"canceled", original.body, "image/png", nil, context.Canceled},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				cache := &catalogImageCache{capacity: 1024}
				first := &blockedImageReader{release: make(chan struct{}), body: tc.body, media: tc.media, err: tc.storageErr}
				retry := &paidMediaReader{body: original.body, contentType: original.contentType}
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				go func() {
					entry, err := cache.read(ctx, first, key, catalogDiagram{})
					if !errors.Is(err, tc.wantErr) || (err != nil && entry.body != nil) {
						t.Errorf("first read got %d bytes, err=%v, want %v", len(entry.body), err, tc.wantErr)
					}
				}()
				synctest.Wait()
				go func() {
					entry, err := cache.read(context.Background(), retry, key, catalogDiagram{})
					if err != nil || string(entry.body) != string(original.body) {
						t.Errorf("waiter did not receive its verified retry: %v", err)
					}
				}()
				synctest.Wait()
				if tc.wantErr == context.Canceled {
					cancel()
				}
				close(first.release)
				synctest.Wait()
				if retry.calls.Load() != 1 || len(cache.entries) != 1 || len(cache.loading) != 0 {
					t.Errorf("got %d retries, %d cached and %d pending", retry.calls.Load(), len(cache.entries), len(cache.loading))
				}
			})
		})
	}
}
