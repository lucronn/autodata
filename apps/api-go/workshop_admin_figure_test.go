package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestWorkshopAdminFigureRequest(t *testing.T) {
	const article = "aaaabbbb-cccc-4444-8888-111122223333"
	const source = "eeeeffff-cccc-4444-8888-111122223333"
	path := adminFigureURL(article, source, 0)
	r := httptest.NewRequest(http.MethodGet, path, nil)
	q := r.URL.Query()
	if r.URL.Path != adminBase+"/api/figure" || q.Get("article") != article || q.Get("source") != source || q.Get("image") != "0" {
		t.Fatalf("unexpected figure link %q", path)
	}

	s := &Server{}
	w := httptest.NewRecorder()
	s.workshopAdminFigure(w, r)
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("valid request without storage got %d", w.Code)
	}
	for _, invalid := range []string{
		adminFigureURL(article, source, -1),
		adminFigureURL(article, "wrong", 0),
		adminFigureURL("", source, 0),
		strings.Replace(path, "image=0", "image=2147483648", 1),
		path + "&image=1",
		path + "&storage_key=foo",
	} {
		w := httptest.NewRecorder()
		s.workshopAdminFigure(w, httptest.NewRequest(http.MethodGet, invalid, nil))
		if w.Code != http.StatusBadRequest {
			t.Errorf("got %d for %q", w.Code, invalid)
		}
	}
}

func TestWorkshopAdminFigureRequiresRetainedAsset(t *testing.T) {
	key := "sources/" + strings.Repeat("a", 16) + "/" + strings.Repeat("a", 64)
	if !validAdminFigure(CatalogImage{ImageID: "diagram", Status: "available", StorageKey: key}) {
		t.Fatal("stored diagram was rejected")
	}
	for _, image := range []CatalogImage{
		{ImageID: "diagram", Status: "unavailable", StorageKey: key},
		{ImageID: "diagram", URL: "https://example.com/diagram.jpg"},
		{ImageID: "diagram", StorageKey: key + "/other"},
		{StorageKey: key},
	} {
		if validAdminFigure(image) {
			t.Errorf("accepted invalid figure %#v", image)
		}
	}
}
