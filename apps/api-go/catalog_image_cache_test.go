package main

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"testing"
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
