package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"math/rand/v2"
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

func cacheTestTrace(size int) (catalogDiagram, []byte) {
	const path = "M0 0H24V16H0Z"
	extra := size - len(testTraceSVG)
	drawing := strings.Repeat(path, 1+extra/len(path)) + strings.Repeat(" ", extra%len(path))
	svg := strings.Replace(testTraceSVG, path, drawing, 1)
	return catalogDiagram{Version: 1, SHA256: paidCatalogSourceHash(svg), Kind: "trace", Width: 24, Height: 16}, []byte(svg)
}

// Vary offsets and span lengths so the encoder has to search for matches
// as it does with the many small contours on a wiring sheet.
func BenchmarkCatalogImageCacheColdWiringTrace(b *testing.B) {
	random := rand.New(rand.NewPCG(42, 7))
	var path strings.Builder
	for path.Len() < 2_660_000 {
		width := random.IntN(16) + 1
		fmt.Fprintf(&path, "m%d %dh%dv1h-%dZ", random.IntN(45)-22, random.IntN(11)-5, width, width)
	}
	drawing := strings.Replace(testTraceSVG, "M0 0H24V16H0Z", path.String(), 1)
	reader := &paidMediaReader{body: []byte(drawing), contentType: "image/svg+xml"}
	diagram := catalogDiagram{Version: 1, SHA256: paidCatalogSourceHash(drawing), Kind: "trace", Width: 24, Height: 16}
	key := "sources/" + diagram.SHA256
	b.SetBytes(int64(len(drawing)))
	b.ReportAllocs()
	var encoded int
	for b.Loop() {
		cache := &catalogImageCache{capacity: catalogImageCacheBytes}
		image, err := cache.readForEncoding(b.Context(), reader, key, diagram, true)
		if err != nil || len(image.gzip) == 0 {
			b.Fatal("missing compressed trace", err)
		}
		encoded = len(image.gzip)
	}
	b.ReportMetric(float64(encoded), "gzip-bytes/op")
}

func TestCatalogImageCacheRepeatedWiringArticle(t *testing.T) {
	// Twelve distinct 2.6 MB traces and three originals exceed the budget
	// if decoded copies survive. A second sequential read then evicts its
	// own next drawing before it can be reused.
	cache := &catalogImageCache{capacity: catalogImageCacheBytes}
	var article []catalogImageRequest
	reader := &paidMediaReader{}
	wantBytes := 0
	for i := range 15 {
		var diagram catalogDiagram
		if i < 12 {
			diagram, reader.body = cacheTestTrace(2_608_000 + i*40)
			reader.contentType = "image/svg+xml"
		} else {
			reader.body = make([]byte, 1<<20)
			copy(reader.body, fmt.Sprintf("\x89PNG\r\n\x1a\nfixture-%d", i))
			reader.contentType = "image/png"
		}
		key := "sources/" + paidCatalogSourceHash(string(reader.body))
		article = append(article, catalogImageRequest{key, diagram})
		cold, err := cache.readForEncoding(t.Context(), reader, key, diagram, true)
		if err != nil || !bytes.Equal(cold.body, reader.body) || &cold.body[0] == &reader.body[0] {
			t.Fatalf("cold image %d: %v", i, err)
		}
		if diagram.Version == 0 {
			wantBytes += len(cold.body)
		} else {
			wantBytes += len(cold.gzip)
		}
	}
	reader.err = errors.New("unexpected storage read")
	for i, request := range article {
		warm, err := cache.readForEncoding(t.Context(), reader, request.key, request.diagram, true)
		if err != nil || warm.key != request.key || warm.diagram != request.diagram {
			t.Fatalf("warm image %d: %v", i, err)
		}
		if request.diagram.Version == 0 {
			if warm.gzip != nil || len(warm.body) != 1<<20 {
				t.Fatal("unexpected original representation")
			}
		} else if warm.body != nil || len(warm.gzip) == 0 || warm.decodedSize() != 2_608_000+i*40 {
			t.Fatal("large gzip hit retained or inflated a decoded drawing")
		}
	}
	if reader.calls.Load() != 15 || len(cache.entries) != 15 || cache.size != wantBytes {
		t.Fatalf("got %d reads, %d entries, %d bytes, want 15, 15, %d", reader.calls.Load(), len(cache.entries), cache.size, wantBytes)
	}
}

func TestCatalogImageCacheMixedTraceWaiters(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		diagram, body := cacheTestTrace(catalogLargeTraceBytes)
		key := "sources/" + diagram.SHA256
		cache := &catalogImageCache{capacity: 64 << 10}
		reader := &blockedImageReader{release: make(chan struct{}), body: body, media: "image/svg+xml"}
		for _, compressed := range []bool{true, false, true, false} {
			go func() {
				entry, err := cache.readForEncoding(t.Context(), reader, key, diagram, compressed)
				if err != nil || len(entry.gzip) == 0 || !compressed && !bytes.Equal(entry.body, body) {
					t.Errorf("mixed reader got incorrect image, gzip=%v err=%v", compressed, err)
				}
			}()
		}
		synctest.Wait()
		close(reader.release)
		synctest.Wait()
		if reader.calls.Load() != 1 || len(cache.loading) != 0 || cache.size == 0 || cache.size > cache.capacity {
			t.Fatal("compressed and identity requests did not share a bounded fill")
		}
		ctx, cancel := context.WithCancel(t.Context())
		cancel()
		for _, compressed := range []bool{true, false} {
			entry, err := cache.readForEncoding(ctx, reader, key, diagram, compressed)
			if !errors.Is(err, context.Canceled) || entry.present() {
				t.Fatal("cancelled request served from the compact cache")
			}
		}
	})
}

func TestCatalogImageCacheDamagedTrace(t *testing.T) {
	diagram, body := cacheTestTrace(catalogLargeTraceBytes)
	key := "sources/" + diagram.SHA256
	reader := &paidMediaReader{body: body, contentType: "image/svg+xml"}
	cache := &catalogImageCache{capacity: catalogImageCacheBytes}
	if _, err := cache.read(t.Context(), reader, key, diagram); err != nil {
		t.Fatal(err)
	}
	for _, compressed := range []bool{true, false} {
		old := cache.get(key, diagram, time.Now())
		old.gzip[0] ^= 1
		repaired, err := cache.readForEncoding(t.Context(), reader, key, diagram, compressed)
		if err != nil || !bytes.Equal(repaired.body, body) || bytes.Equal(repaired.gzip, old.gzip) {
			t.Fatal("damaged stream was not reloaded", err)
		}
		// Another reader reporting the old damage cannot remove the new fill.
		cache.discardTrace(old)
		if len(cache.entries) != 1 || cache.size != len(repaired.gzip) {
			t.Fatal("late eviction removed the replacement")
		}
	}
	if reader.calls.Load() != 3 {
		t.Fatal("expected exactly one replacement per damaged stream")
	}
	stored := cache.get(key, diagram, time.Now())
	if cache.get(key, diagram, stored.expires).present() || cache.size != 0 {
		t.Fatal("expired compact entry remained cached")
	}
}

func TestCatalogImageCacheTraceIdentityRequiresExactLengthTrailerAndDigest(t *testing.T) {
	diagram, body := cacheTestTrace(catalogLargeTraceBytes + 32)
	encoded := encodeLargeCatalogTrace(body)
	if len(encoded) == 0 {
		t.Fatal("missing compressed trace")
	}
	for _, tc := range []struct {
		name   string
		size   int
		stream []byte
	}{
		{"short", len(body) - 1, encoded},
		{"long", len(body) + 1, encoded},
		{"oversized", diagramMaxBytes + 1, encoded},
		{"truncated", len(body), encoded[:len(encoded)-1]},
		{"concatenated", len(body), bytes.Repeat(encoded, 2)},
		{"wrong digest", len(body), encoded},
	} {
		t.Run(tc.name, func(t *testing.T) {
			entry := cachedCatalogImage{diagram: diagram, gzip: tc.stream,
				compact: &compressedCatalogTrace{decodedSize: tc.size, gzipHash: sha256.Sum256(tc.stream)}}
			if tc.name == "wrong digest" {
				entry.diagram.SHA256 = strings.Repeat("0", 64)
			}
			if entry.restoreTrace(false) || entry.body != nil {
				t.Fatal("invalid identity image returned")
			}
		})
	}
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
