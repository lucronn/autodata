package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

const testTraceSVG = `<svg xmlns="http://www.w3.org/2000/svg" width="24" height="16" viewBox="0 0 24 16"><path fill="#ffffff" fill-rule="evenodd" d="M0 0H24V16H0Z"/><path fill="#112233" fill-rule="evenodd" d="M1 1V4H5V1ZM8 8H12V12H8Z"/></svg>`

const testGeometrySVG = `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="24" height="16" viewBox="0 0 24 16">
<defs><g id="glyph-0-1"><path d="M 0 0 C 0 1 1 2 3 4 Z"/></g></defs>
<rect x="0" y="0" width="24" height="16" fill="rgb(100%, 100%, 100%)" fill-opacity="1"/>
<g fill-opacity="1" fill="rgb(1.234%, 0%, 0%)"><use xlink:href="#glyph-0-1" x="6.25" y="8"/></g>
<path stroke-linecap="butt" stroke-linejoin="miter" stroke-width="1.2" stroke-miterlimit="4" stroke-dasharray="1 2" stroke-dashoffset="0.5" transform="matrix(1,0,0,1,1,1)" stroke-opacity="1" stroke="rgb(0%,0%,0%)" fill="none" d="M 0 0 L 8 12 "/>
</svg>`

func TestCatalogDiagramAccept(t *testing.T) {
	for _, value := range []string{"image/svg+xml", "image/webp,image/svg+xml,image/*,*/*;q=0.8", "IMAGE/SVG+XML; q=0.5"} {
		if !acceptsCatalogDiagram(http.Header{"Accept": {value}}) {
			t.Errorf("explicit SVG missing for %q", value)
		}
	}
	for _, value := range []string{"", "*/*", "image/*", "image/png", "image/svg+xml;q=0,image/*", "image/svg+xml;q=2", "image/svg+xml;q=bogus", "application/image/svg+xml"} {
		if acceptsCatalogDiagram(http.Header{"Accept": {value}}) {
			t.Errorf("unexpected SVG for %q", value)
		}
	}
}

func TestCatalogDiagramDimensions(t *testing.T) {
	d := catalogDiagram{Version: 1, Kind: "trace", SHA256: paidCatalogSourceHash(testTraceSVG)}
	for _, size := range []struct {
		width, height int
		valid         bool
	}{
		{8192, 1, true}, {1, 8193, false}, {4000, 4000, true}, {4000, 4001, false}, {0, 10, false},
	} {
		d.Width, d.Height = size.width, size.height
		if d.valid() != size.valid {
			t.Errorf("unexpected metadata validation for %dx%d", size.width, size.height)
		}
	}
}

func TestCatalogDiagramPathVocabulary(t *testing.T) {
	previous := regexp.MustCompile(`^\s*[Mm][MmZzLlHhVvCcSsQqTtAaEe0-9+.,\s-]+$`)
	check := func(path string) {
		t.Helper()
		if got, want := validDiagramPath(path), previous.MatchString(path); got != want {
			t.Fatalf("path %q accepted=%t, want %t", path, got, want)
		}
	}
	for _, path := range []string{"", " ", "m", "\tm", "\t\n\f\r M.5,-1e+3Z", "m0\u00a0", "Ｍ1"} {
		check(path)
	}
	// Exercise every byte before, in place of, and after the initial move.
	for n := range 256 {
		value := string([]byte{byte(n)})
		check(value + "M0")
		check(" " + value + "0")
		check("m" + value)
		check("M0" + value + "Z")
	}
}

func BenchmarkCatalogDiagramLargeTrace(b *testing.B) {
	path := strings.Repeat("m1 2h5v4h-5Z", 256*1024)
	body := []byte(strings.Replace(testTraceSVG, "M1 1V4H5V1ZM8 8H12V12H8Z", path, 1))
	d := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16}
	b.Run("Path", func(b *testing.B) {
		b.SetBytes(int64(len(path)))
		for b.Loop() {
			if !validDiagramPath(path) {
				b.Fatal("rejected path")
			}
		}
	})
	b.Run("SVG", func(b *testing.B) {
		b.SetBytes(int64(len(body)))
		for b.Loop() {
			if !validCatalogDiagram(body, d) {
				b.Fatal("rejected trace")
			}
		}
	})
}

func TestCatalogDiagramStoredTrace(t *testing.T) {
	// Exercise the storage reader with the same large path size as a wiring sheet.
	large := strings.Replace(testTraceSVG, "M0 0H24V16H0Z", strings.Repeat("M0 0H24V16H0Z", 90000), 1)
	for _, tc := range []struct {
		name, payload string
		valid         bool
	}{
		{"large trace", large, true},
		{"incomplete document", strings.TrimSuffix(testTraceSVG, "</svg>"), false},
		{"duplicate drawing", testTraceSVG + testTraceSVG, false},
		{"unexpected element", strings.Replace(testTraceSVG, "</svg>", "<title>extra</title></svg>", 1), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "image/svg+xml")
				w.Header().Set("Content-Length", strconv.Itoa(len(tc.payload)))
				w.Header().Set("Last-Modified", time.Now().UTC().Format(http.TimeFormat))
				io.WriteString(w, tc.payload)
			}))
			defer server.Close()
			reader := newMinioImageTestReader(t, server.Listener.Addr().String(), nil)
			d := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16, SHA256: paidCatalogSourceHash(tc.payload)}
			key := "sources/" + d.SHA256[:16] + "/" + d.SHA256
			cache := &catalogImageCache{capacity: catalogImageCacheBytes}
			entry, err := cache.read(t.Context(), reader, key, d)
			if !tc.valid {
				if err == nil || entry.body != nil || cache.size != 0 {
					t.Fatal("invalid drawing returned or cached")
				}
				return
			}
			if err != nil || string(entry.body) != tc.payload {
				t.Fatalf("trace read failed: %v", err)
			}
			decoded, err := gzip.NewReader(bytes.NewReader(entry.gzip))
			if err != nil {
				t.Fatal(err)
			}
			defer decoded.Close()
			body, err := io.ReadAll(decoded)
			if err != nil || string(body) != tc.payload {
				t.Fatal("compressed drawing changed")
			}
		})
	}
}

func TestCatalogDiagramTracePaletteLimit(t *testing.T) {
	d := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16}
	const root = `<svg xmlns="http://www.w3.org/2000/svg" width="24" height="16" viewBox="0 0 24 16">`
	const path = `<path fill="#112233" fill-rule="evenodd" d="M0 0H24V16H0Z"/>`
	atLimit := root + strings.Repeat(path, 8192)
	if !validCatalogDiagram([]byte(atLimit+"</svg>"), d) || validCatalogDiagram([]byte(atLimit+path+"</svg>"), d) {
		t.Fatal("trace validator must accept up to 8192 color paths")
	}
}

func TestCatalogDiagramTraceOpacity(t *testing.T) {
	d := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16}
	accepts := func(attr string) bool {
		svg := strings.Replace(testTraceSVG, "<path ", "<path "+attr+" ", 1)
		return validCatalogDiagram([]byte(svg), d)
	}
	for _, opacity := range []string{"0.00392157", "0.50196078", "0.99607843"} {
		if !accepts(`fill-opacity="` + opacity + `"`) {
			t.Errorf("rejected trace opacity %q", opacity)
		}
	}
	for _, attr := range []string{
		`fill-opacity="0.00000000"`, `fill-opacity="1.00000000"`, `fill-opacity="0.50000000"`,
		`fill-opacity="0.50196078" onload="x"`, `opacity="0.50196078"`, `fill-opacity="url(#a)"`,
	} {
		if accepts(attr) {
			t.Errorf("accepted unsupported trace attribute %q", attr)
		}
	}
}

func TestCatalogDiagramTracePercentages(t *testing.T) {
	d := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16}
	accepts := func(fill, opacity string) bool {
		attrs := `fill="` + fill + `"`
		if opacity != "" {
			attrs += ` fill-opacity="` + opacity + `"`
		}
		svg := strings.Replace(testTraceSVG, `fill="#112233"`, attrs, 1)
		return validCatalogDiagram([]byte(svg), d)
	}
	const fill = "rgb(1.36986301%,49.31506849%,98.63013699%)"
	const opacity = "0.28627451" // alpha 73, premultiplied channels 1, 36, 72.
	if !accepts(fill, opacity) || !accepts("rgb(0.00000000%,33.33333333%,100.00000000%)", "0.01176471") {
		t.Fatal("rejected a generated translucent trace color")
	}
	for _, other := range []string{"", "1.00000000", "0.50196078"} {
		if accepts(fill, other) {
			t.Errorf("accepted percentages with incompatible opacity %q", other)
		}
	}
	for _, invalid := range []string{
		"100.00000001%", "-1.36986301%", "01.36986301%", "1.3698630%", "1.369863010%",
		"1.36986301", "1.36986302%", " 1.36986301%", "1.36986301% ", "1.36986301%,0.00000000%",
	} {
		if accepts(strings.Replace(fill, "1.36986301%", invalid, 1), opacity) {
			t.Errorf("accepted invalid trace channel %q", invalid)
		}
	}
}

func TestCatalogDiagramRestrictsVectorVocabulary(t *testing.T) {
	d := catalogDiagram{Version: 1, Kind: "geometry", Width: 24, Height: 16}
	if !validCatalogDiagram([]byte(testGeometrySVG), d) {
		t.Fatal("Cairo geometry rejected")
	}
	mutate := func(old, new string) string { return strings.Replace(testGeometrySVG, old, new, 1) }
	for name, svg := range map[string]string{
		"wrong dimensions":        mutate(`width="24"`, `width="23"`),
		"wrong coordinate system": mutate("0 0 24 16", "0 0 48 32"),
		"external href":           mutate("#glyph-0-1", "https://example.invalid/#glyph-0-1"),
		"duplicate xlink":         mutate(`xmlns:xlink=`, `xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:xlink=`),
		"unqualified href":        mutate("xlink:href", "href"),
		"invalid stroke offset":   mutate(`stroke-dashoffset="0.5"`, `stroke-dashoffset="var(--offset)"`),
		"missing glyph":           mutate("#glyph-0-1", "#glyph-0-2"),
		"recursive use":           mutate("<defs>", `<defs><use xlink:href="#glyph-0-1" x="0" y="0"/>`),
		"untrusted namespace":     mutate(diagramXLink, "https://example.invalid"),
		"image":                   mutate("<defs>", `<image href="data:image/png;base64,AA=="/><defs>`),
		"script":                  mutate("<defs>", `<script>alert(1)</script><defs>`),
		"event":                   mutate("<rect ", `<rect onload="x" `),
		"stylesheet":              mutate("<rect ", `<rect style="fill:red" `),
		"linked fill":             mutate(`fill="none"`, `fill="url(#glyph-0-1)"`),
		"foreign content":         mutate("<defs>", `<foreignObject/><defs>`),
		"duplicate attribute":     mutate(`x="0"`, `x="0" x="2"`),
		"processing instruction":  `<?xml-stylesheet href="https://example.invalid"?>` + testGeometrySVG,
		"doctype":                 "<!DOCTYPE svg>" + testGeometrySVG,
		"second root":             testGeometrySVG + testTraceSVG,
		"truncated":               strings.TrimSuffix(testGeometrySVG, "</svg>"),
		"oversize":                testGeometrySVG + strings.Repeat(" ", diagramMaxBytes),
	} {
		if validCatalogDiagram([]byte(svg), d) {
			t.Errorf("accepted %s", name)
		}
	}
	d.Kind = "trace"
	if !validCatalogDiagram([]byte(testTraceSVG), d) || validCatalogDiagram([]byte(testGeometrySVG), d) {
		t.Fatal("trace format validation failed")
	}
}

type diagramMediaStore struct {
	*paidMediaCatalog
	diagram catalogDiagram
	key     string
	reads   int
}

func (store *diagramMediaStore) catalogDiagramForImage(_ context.Context, key string) (catalogDiagram, bool) {
	store.reads++
	return store.diagram, key == store.key
}

type diagramMediaReader struct {
	original *paidMediaReader
	vector   *paidMediaReader
	key      string
}

func (reader *diagramMediaReader) ReadImage(ctx context.Context, key string) ([]byte, string, error) {
	if key == reader.key {
		return reader.original.ReadImage(ctx, key)
	}
	return reader.vector.ReadImage(ctx, key)
}

func diagramMediaFixture() (*Server, *diagramMediaStore, *paidMediaGrant, *diagramMediaReader, Principal, paidCatalogImageReference) {
	s, c, g, r, p, ref := paidMediaFixture()
	d := catalogDiagram{Version: 1, Kind: "trace", Width: 24, Height: 16, SHA256: paidCatalogSourceHash(testTraceSVG)}
	store := &diagramMediaStore{paidMediaCatalog: c, diagram: d, key: ref.ObjectKey}
	reader := &diagramMediaReader{original: r, vector: &paidMediaReader{body: []byte(testTraceSVG), contentType: "image/svg+xml"}, key: ref.ObjectKey}
	s.catalog = store
	s.catalogImageReader = reader
	s.catalogImageCache = &catalogImageCache{capacity: 1024}
	return s, store, g, reader, p, ref
}

func diagramMediaRequest(t *testing.T, s *Server, p Principal, ref paidCatalogImageReference, accept string, encodings ...string) *httptest.ResponseRecorder {
	t.Helper()
	token, err := sealPaidCatalogImageReference(ref, s.catalogImageKey, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	request := httptest.NewRequest("GET", "/v1/catalog/images/"+token, nil)
	request.SetPathValue("token", token)
	request.Header.Set("Accept", accept)
	for _, encoding := range encodings {
		request.Header.Add("Accept-Encoding", encoding)
	}
	w := httptest.NewRecorder()
	if ref.CustomerAccountID == workshopOpenDemoImageAccountID {
		s.serveOpenDemoCatalogImage(w, request)
	} else {
		s.servePaidCatalogImage(w, request, p)
	}
	return w
}

func TestCatalogDiagramAuthorizedDeliveryAndWithdrawal(t *testing.T) {
	s, c, g, r, p, ref := diagramMediaFixture()
	svg := func() {
		t.Helper()
		w := diagramMediaRequest(t, s, p, ref, "image/svg+xml")
		if w.Code != 200 || w.Header().Get("Content-Type") != "image/svg+xml" || w.Body.String() != testTraceSVG ||
			w.Header().Get("Cache-Control") != "private, no-store" || w.Header().Get("Vary") != "Accept, Accept-Encoding" ||
			!strings.Contains(w.Header().Get("Content-Security-Policy"), "sandbox") {
			t.Fatalf("invalid diagram response %d %v", w.Code, w.Header())
		}
	}
	svg()
	svg()
	digest := c.diagram.SHA256
	if r.vector.key != "sources/"+digest[:16]+"/"+digest || r.vector.calls.Load() != 1 || r.original.calls.Load() != 0 || c.reads != 2 || g.calls.Load() != 4 {
		t.Fatal("warm media did not reauthorize, or storage bytes were fetched again")
	}
	g.errorAfterFirst = ErrVehicleGrantRevoked
	if w := diagramMediaRequest(t, s, p, ref, "image/svg+xml"); w.Code != 403 || c.reads != 2 {
		t.Fatal("revoked grant reached diagram metadata")
	}
	g.errorAfterFirst = nil
	ref.CustomerAccountID = workshopOpenDemoImageAccountID
	svg()
	c.view.Withdrawn = true
	if w := diagramMediaRequest(t, s, p, ref, "image/svg+xml"); w.Code != 410 || c.reads != 3 {
		t.Fatal("withdrawn demo reached diagram metadata")
	}
	c.view.Withdrawn = false
	c.source.Images = nil
	if w := diagramMediaRequest(t, s, p, ref, "image/svg+xml"); w.Code != 404 || c.reads != 3 {
		t.Fatal("removed source asset reached diagram metadata")
	}
}

func TestCatalogDiagramGeometryTiming(t *testing.T) {
	s, store, _, reader, principal, ref := diagramMediaFixture()
	store.diagram.Kind = "geometry"
	store.diagram.SHA256 = paidCatalogSourceHash(testGeometrySVG)
	reader.vector.body = []byte(testGeometrySVG)
	w := diagramMediaRequest(t, s, principal, ref, "image/svg+xml")
	timing := w.Header().Values("Server-Timing")
	if w.Code != http.StatusOK || w.Body.String() != testGeometrySVG ||
		!slices.Contains(timing, "workshop-figure-svg") || slices.Contains(timing, "workshop-figure-trace") {
		t.Fatalf("unexpected geometry response %d with timing %v", w.Code, timing)
	}
}

func TestCatalogDiagramRasterRetryChecksTheSameArticleAccess(t *testing.T) {
	s, store, grant, reader, principal, ref := diagramMediaFixture()
	s.workshopOpenDemoHost = "cars.example"
	retry := func() *httptest.ResponseRecorder {
		t.Helper()
		token, err := sealPaidCatalogImageReference(ref, s.catalogImageKey, time.Now())
		if err != nil {
			t.Fatal(err)
		}
		r := httptest.NewRequest("GET", "https://cars.example/v1/catalog/images/"+token+"?format=raster", nil)
		r.SetPathValue("token", token)
		r.Header.Set("Accept", "image/svg+xml,image/*")
		w := httptest.NewRecorder()
		if s.workshopOpenDemoImageRequest(r) {
			s.serveOpenDemoCatalogImage(w, r)
			r.URL.RawQuery += "&extra=1"
			if s.workshopOpenDemoImageRequest(r) {
				t.Fatal("unexpected demo query accepted")
			}
		} else {
			s.servePaidCatalogImage(w, r, principal)
		}
		return w
	}
	vector := diagramMediaRequest(t, s, principal, ref, "image/svg+xml")
	timing := vector.Header().Values("Server-Timing")
	if !slices.Contains(timing, "workshop-figure-svg") || !slices.Contains(timing, "workshop-figure-trace") {
		t.Fatalf("missing trace timing markers: %v", timing)
	}
	checkRaster := func() {
		t.Helper()
		w := retry()
		timing := w.Header().Values("Server-Timing")
		if w.Code != 200 || w.Header().Get("Content-Type") != "image/png" || w.Body.String() != string(reader.original.body) ||
			slices.Contains(timing, "workshop-figure-svg") || slices.Contains(timing, "workshop-figure-trace") || store.reads != 1 {
			t.Fatal("raster retry failed or renegotiated the cached diagram")
		}
	}
	checkRaster()
	grant.errorAfterFirst = ErrVehicleGrantRevoked
	if retry().Code != 403 {
		t.Fatal("raster retry ignored revoked access")
	}
	ref.CustomerAccountID = workshopOpenDemoImageAccountID
	checkRaster()
	store.view.Withdrawn = true
	if retry().Code != 410 || reader.original.calls.Load() != 2 {
		t.Fatal("withdrawn demo reached original bytes")
	}
}

func TestCatalogImageCacheOnlyReusesNegotiatedArticleBytes(t *testing.T) {
	s, c, grant, reader, principal, ref := diagramMediaFixture()
	ref.ObjectKey = "procedure-images/" + paidCatalogSourceHash(string(reader.original.body))
	reader.key = ref.ObjectKey
	c.source.Images[0].StorageKey = ref.ObjectKey
	c.view.Article.Images[0].StorageKey = ref.ObjectKey
	read := func(projection, accept string, calls int32) {
		t.Helper()
		ref.Projection = projection
		w := diagramMediaRequest(t, s, principal, ref, accept)
		if w.Code != 200 || w.Body.String() != string(reader.original.body) || reader.original.calls.Load() != calls {
			t.Fatalf("%s %q returned %d with %d storage reads, want %d", projection, accept, w.Code, reader.original.calls.Load(), calls)
		}
	}
	const images = "image/webp,image/svg+xml,image/*"
	read("article", images, 1)
	read("article", images, 1)
	read("source", images, 2)
	read("article", "", 3)
	read("article", "*/*", 4)
	read("article", images, 4)
	if grant.calls.Load() != 12 {
		t.Fatal("warm image bypassed grant recheck")
	}
}

func TestCatalogDiagramFallsBackToOriginal(t *testing.T) {
	for _, reason := range []string{"Original", "no explicit SVG", "metadata missing", "version", "kind", "dimensions", "digest", "MIME", "unsafe SVG", "storage error", "withdrawn mapping"} {
		t.Run(reason, func(t *testing.T) {
			s, c, _, r, p, ref := diagramMediaFixture()
			accept := "image/svg+xml"
			switch reason {
			case "Original":
				ref.Projection = "source"
			case "no explicit SVG":
				accept = "image/*"
			case "metadata missing":
				c.diagram = catalogDiagram{}
			case "version":
				c.diagram.Version = 2
			case "kind":
				c.diagram.Kind = "unknown"
			case "dimensions":
				c.diagram.Width = 25
			case "digest":
				c.diagram.SHA256 = strings.Repeat("f", 64)
			case "MIME":
				r.vector.contentType = "image/png"
			case "unsafe SVG":
				r.vector.body = []byte(strings.Replace(testTraceSVG, "<path ", `<path onload="x" `, 1))
				c.diagram.SHA256 = paidCatalogSourceHash(string(r.vector.body))
			case "storage error":
				r.vector.err = errors.New("storage unavailable")
			case "withdrawn mapping":
				if w := diagramMediaRequest(t, s, p, ref, accept); w.Body.String() != testTraceSVG {
					t.Fatal("did not warm cache")
				}
				c.key = ""
			}
			w := diagramMediaRequest(t, s, p, ref, accept, "gzip")
			if w.Code != 200 || w.Header().Get("Content-Encoding") != "" || w.Header().Get("Content-Type") != "image/png" || w.Body.String() != string(r.original.body) || r.original.calls.Load() != 1 {
				t.Fatalf("lost original: status %d", w.Code)
			}
			if slices.Contains(w.Header().Values("Server-Timing"), "workshop-figure-trace") {
				t.Fatal("original response advertised an exact trace")
			}
			if (reason == "Original" || reason == "no explicit SVG") && (c.reads != 0 || r.vector.calls.Load() != 0) {
				t.Fatal("ineligible request attempted a derivative lookup")
			}
			if reason != "Original" && w.Header().Get("Vary") != "Accept, Accept-Encoding" {
				t.Fatal("fallback omitted Vary")
			}
			if reason != "withdrawn mapping" && len(s.catalogImageCache.entries) != 0 {
				t.Fatal("invalid derivative was cached")
			}
		})
	}
}

func TestCatalogDiagramGzip(t *testing.T) {
	t.Run("small", func(t *testing.T) { checkCatalogDiagramGzip(t, len(testTraceSVG)) })
	t.Run("compact", func(t *testing.T) { checkCatalogDiagramGzip(t, catalogLargeTraceBytes) })
}

func checkCatalogDiagramGzip(t *testing.T, size int) {
	s, c, grant, r, p, ref := diagramMediaFixture()
	s.catalogImageCache.capacity = catalogImageCacheBytes
	c.diagram, r.vector.body = cacheTestTrace(size)
	for _, tc := range []struct {
		accepted []string
		want     string
	}{
		{[]string{"br, gzip"}, "gzip"},
		{nil, ""},
		{[]string{"gzip;q=0", "*;q=1"}, ""},
		{[]string{"identity;q=1, gzip;q=0.3"}, ""},
		{[]string{"*"}, "gzip"},
	} {
		w := diagramMediaRequest(t, s, p, ref, "image/svg+xml", tc.accepted...)
		if w.Code != http.StatusOK || w.Header().Get("Content-Encoding") != tc.want ||
			w.Header().Get("Content-Length") != strconv.Itoa(w.Body.Len()) ||
			!slices.Contains(w.Header().Values("Server-Timing"), "workshop-figure-trace") ||
			w.Header().Get("Server-Timing") != `workshop-figure-size;desc="`+strconv.Itoa(size)+`"` ||
			w.Header().Get("Cache-Control") != "private, no-store" || w.Header().Get("Vary") != "Accept, Accept-Encoding" {
			t.Fatalf("invalid diagram encoding for %q: %d %v", tc.accepted, w.Code, w.Header())
		}
		var payload io.Reader = w.Body
		if tc.want == "gzip" {
			stored := w.Body.Len()
			if size < catalogLargeTraceBytes {
				stored += size
			}
			if w.Body.Len() >= size || s.catalogImageCache.size != stored {
				t.Fatal("wrong compressed size or cache accounting")
			}
			reader, err := gzip.NewReader(w.Body)
			if err != nil {
				t.Fatal(err)
			}
			defer reader.Close()
			payload = reader
		}
		decoded, err := io.ReadAll(payload)
		if err != nil || !bytes.Equal(decoded, r.vector.body) {
			t.Fatal("diagram bytes changed", err)
		}
	}
	if r.vector.calls.Load() != 1 || r.original.calls.Load() != 0 || c.reads != 5 || grant.calls.Load() != 10 {
		t.Fatal("encoding change bypassed reauthorization or fetched new bytes")
	}

	token, err := sealPaidCatalogImageReference(ref, s.catalogImageKey, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest("GET", "/v1/catalog/images/"+token, nil)
	req.SetPathValue("token", token)
	req.Header.Set("Accept", "image/svg+xml")
	req.Header.Set("Accept-Encoding", "gzip")
	req.Header.Set("Range", "bytes=0-31")
	w := httptest.NewRecorder()
	s.servePaidCatalogImage(w, req, p)
	if w.Code != http.StatusOK || w.Header().Get("Content-Encoding") != "" ||
		!bytes.Equal(w.Body.Bytes(), r.vector.body) || r.vector.calls.Load() != 1 {
		t.Fatal("range request lost the original identity response")
	}
	grant.errorAfterFirst = ErrVehicleGrantRevoked
	if w := diagramMediaRequest(t, s, p, ref, "image/svg+xml", "gzip"); w.Code != 403 || c.reads != 6 {
		t.Fatal("revoked grant reached the warm cache")
	}
}
