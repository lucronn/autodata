package main

import (
	"context"
	"encoding/json"
	"net/http"
	"slices"
	"strings"
	"testing"
)

func TestWorkshopPartDiagramCategories(t *testing.T) {
	for _, category := range []string{
		"Component Location Diagrams", "Parts Diagram", "Shop Parts Illustrations",
		"Parts Breakdown", "Exploded View", "EXPLODED PARTS VIEWS",
	} {
		if !workshopPartDiagramCategory.MatchString(category) {
			t.Errorf("missed parts drawing category %q", category)
		}
	}
	for _, category := range []string{
		"", "Diagrams", "Wiring Diagrams", "Connector Views", "Electrical Charts",
		"Electrical Component Location Diagrams", "Parts and Labor", "Service and Repair",
		"Technical Service Bulletins", "Parts Diagrams and Wiring",
	} {
		if workshopPartDiagramCategory.MatchString(category) {
			t.Errorf("unrelated category %q advertised a parts drawing", category)
		}
	}
}

func TestWorkshopPartDiagramViewRevision(t *testing.T) {
	for _, origin := range []string{"source", "canonical"} {
		article := CatalogArticle{
			CanonicalArticleID: stringPointer("article"), SourceRevisionID: stringPointer("source"),
			ContentOrigin: &origin, Availability: "available",
			Document: &CatalogDocument{Blocks: []CatalogDocumentBlock{{Type: "image", AssetID: "pump"}}},
		}
		if origin == "canonical" {
			article.CanonicalRevisionID = stringPointer("published")
		}
		before := catalogArticleLifecycle(article)
		raw, err := json.Marshal(before)
		if err != nil || strings.Contains(string(raw), `"part_diagram"`) {
			t.Errorf("%s article should omit an unset diagram flag", origin)
		}
		article.PartDiagram = workshopPartDiagramCategory.MatchString("Component Location Diagrams")
		after := catalogArticleLifecycle(article)
		if *before.ViewRevision == *after.ViewRevision {
			t.Errorf("%s view must refresh after diagram classification changes", origin)
		}
		raw, err = json.Marshal(after)
		if err != nil || !strings.Contains(string(raw), `"part_diagram":true`) || strings.Contains(string(raw), "Component Location Diagrams") {
			t.Errorf("%s article should expose only the diagram flag", origin)
		}
	}
}

func TestCatalogArticleCategoriesFromDescriptors(t *testing.T) {
	for _, tc := range []struct {
		article CatalogArticle
		want    string
	}{
		{CatalogArticle{Title: "Inspect brakes", ServiceSchedule: "Severe Service"}, "maintenance"},
		{CatalogArticle{Title: "Front Disc Brake Pads Replacement"}, "brakes"},
		{CatalogArticle{Title: "Brake Master Cylinder Reservoir Filling"}, "brakes"},
		{CatalogArticle{Title: "Engine Oil Leak After Oil Filter Replacement"}, "engine"},
		{CatalogArticle{Title: "Engine Coolant Temperature Sensor"}, "cooling"},
		{CatalogArticle{Title: "Fuel pump testing"}, "fuel-emissions"},
		{CatalogArticle{Title: "ATF Filter Removal (Fluid Filter - A/T)"}, "transmission"},
		{CatalogArticle{Title: "Steering wheel removal"}, "steering-suspension"},
		{CatalogArticle{Title: "Tire and Wheel Removal and Installation"}, "wheels-tires"},
		{CatalogArticle{Title: "Battery"}, "electrical"},
		{CatalogArticle{Title: "AC Blows Warm or Poor Performance"}, "hvac"},
		{CatalogArticle{Title: "Oily substance inside windshield near rear-view mirror"}, "body"},
		{CatalogArticle{Title: "Front seat belt replacement"}, "safety"},
		{CatalogArticle{Title: "LIN Bus Diagnostic Information"}, "diagnostics"},
		{CatalogArticle{Title: "Removal", Component: "Suspension"}, "steering-suspension"},
		{CatalogArticle{Title: "Normal service", Kind: "scheduled_maintenance"}, "maintenance"},
		{CatalogArticle{Title: "Fastener caution", Body: "Repair the engine"}, "general"},
	} {
		if got := catalogArticleCategory(&tc.article); got != tc.want {
			t.Errorf("category for %q = %q, want %q", tc.article.Title, got, tc.want)
		}
	}
}

func TestCatalogIndexCategoryCountsBeforePagingAndFiltering(t *testing.T) {
	server, store, grants := paidHTTPServer()
	grants.err = nil
	store.progress = &CatalogArticleProgress{Complete: true, Status: "completed"}
	ids := fillPaidIndexPageFixture(store, 245)
	for index, id := range ids {
		if index%2 == 0 {
			article := store.articles[id]
			article.Title = strings.Replace(article.Title, "Brake", "Engine", 1)
			store.articles[id] = article
		}
	}
	handler := server.Handler()
	get := func(query string) CatalogArticlesResponse {
		t.Helper()
		res := callCatalogIndexPage(handler, query, catalogIndexLivePagesPreference, "")
		var body CatalogArticlesResponse
		if res.Code != http.StatusOK || json.Unmarshal(res.Body.Bytes(), &body) != nil || body.Items == nil || body.Categories == nil {
			t.Fatalf("invalid index for %q (status %d)", query, res.Code)
		}
		return body
	}
	want := []CatalogArticleCategory{{"brakes", "Brakes", 122}, {"engine", "Engine", 123}}
	all := get("")
	if !slices.Equal(all.Categories, want) || len(all.Items) != 100 || all.Items[0].Category != "engine" {
		t.Fatalf("first page categories = %+v", all.Categories)
	}
	bundle, ok := server.workshopArticleIndex(context.Background(), server.auth.(*fakeAuthenticator).principal, paidTestConfiguration, "CA", catalogIndexPageRequest{})
	if !ok || !slices.Equal(bundle.Categories, want) || len(bundle.Items) != 100 || bundle.Items[1].Category != "brakes" {
		t.Fatalf("bundle categories = %+v, ok = %t", bundle.Categories, ok)
	}
	for _, pageQuery := range []string{"&offset=100", "&anchor=" + ids[205]} {
		body := get("&category=brakes" + pageQuery)
		if !slices.Equal(body.Categories, want) || body.Page == nil || body.Page.Offset != 100 || body.Page.Total != 122 || len(body.Items) != 22 {
			t.Fatalf("wrong category page %+v, counts %+v", body.Page, body.Categories)
		}
		for i, article := range body.Items {
			if article.ID != ids[201+2*i] || article.Category != "brakes" || article.Body != "" || article.Document != nil {
				t.Fatalf("wrong filtered descriptor on row %d", i)
			}
		}
	}
	// 024, 124, 224 and 240 through 245 match before filtering.
	search := get("&q=procedure+24&category=brakes")
	if search.Page != nil || len(search.Items) != 6 || !slices.Equal(search.Categories, []CatalogArticleCategory{{"brakes", "Brakes", 6}, {"engine", "Engine", 3}}) {
		t.Fatalf("search counts = %+v, rows = %d", search.Categories, len(search.Items))
	}
	title := get("&title=Engine+procedure+001&category=brakes")
	if len(title.Items) != 0 || !slices.Equal(title.Categories, []CatalogArticleCategory{{"engine", "Engine", 1}}) {
		t.Fatalf("exact title counts = %+v, rows = %d", title.Categories, len(title.Items))
	}
	stale := get("&category=old-name")
	if !slices.Equal(stale.Categories, want) || len(stale.Items) != 0 || stale.Page != nil {
		t.Fatal("stale category should offer alternatives and no results")
	}
	if empty := get("&q=nomatch"); len(empty.Items) != 0 || len(empty.Categories) != 0 {
		t.Fatal("empty search should have empty arrays")
	}
}

func TestCatalogIndexCategoryValidation(t *testing.T) {
	server, store, grants := paidHTTPServer()
	grants.err = nil
	handler := server.Handler()
	for _, category := range []string{"", "Brakes", "brakes&category=engine", "-engine", "2fast", "brakes--engine", "a+word", strings.Repeat("a", 65)} {
		res := callCatalogIndexPage(handler, "&category="+category, "", "")
		if res.Code != http.StatusUnprocessableEntity || !strings.Contains(res.Body.String(), "INVALID_REQUEST") || store.protected != 0 {
			t.Errorf("category %q: status %d, protected calls %d", category, res.Code, store.protected)
		}
	}
}

func TestOpenDemoCatalogCategoriesOnlyCountReadableArticles(t *testing.T) {
	server, store, _ := paidHTTPServer()
	server.auth = &fakeAuthenticator{err: ErrUnauthenticated}
	server.workshopOpenDemoHost = workshopOpenDemoHost("1", "test", "http://localhost:3013")
	ids := fillPaidIndexPageFixture(store, 2)
	hidden := store.articles[ids[1]]
	hidden.Title, hidden.Availability = "Engine", "unavailable"
	store.articles[hidden.ID] = hidden
	handler := server.Handler()
	for _, tc := range []struct {
		query, preference string
		rows              int
	}{
		{"", "", 2},
		{"", catalogDemoReadableIndexPreference, 1},
		{"&category=engine", "", 0},
		{"&category=brakes", catalogDemoReadableIndexPreference, 1},
	} {
		res := callCatalogIndexPage(handler, "&demo=1"+tc.query, tc.preference, "localhost:3013")
		var body CatalogArticlesResponse
		if res.Code != http.StatusOK || json.Unmarshal(res.Body.Bytes(), &body) != nil || len(body.Items) != tc.rows ||
			!slices.Equal(body.Categories, []CatalogArticleCategory{{"brakes", "Brakes", 1}}) {
			t.Fatalf("demo query %q: status %d, categories %+v, rows %d", tc.query, res.Code, body.Categories, len(body.Items))
		}
	}
}

func TestServiceIntervalsSortBeforeIndexPaging(t *testing.T) {
	items := make([]CatalogArticle, 101)
	for i := range items {
		items[i] = CatalogArticle{Title: "Inspect belt", Component: "Maintenance"}
	}
	items[0] = CatalogArticle{ID: "normal", Title: "120000 Miles or 192000 Kilometers", ServiceSchedule: "Normal Service"}
	items[2] = CatalogArticle{ID: "severe", Title: items[0].Title, ServiceSchedule: "Severe Service"}
	items[100] = CatalogArticle{ID: "early", Title: "7,500 miles or 12,000 kilometers", Component: "Maintenance"}
	ordered, _ := categorizeCatalogArticles(items, "maintenance", false)
	first, page := (catalogIndexPageRequest{}).selectPage(ordered)
	if page.Total != 101 || first[0].ID != "early" || first[1].Title != "Inspect belt" || first[2].ID != "normal" || ordered[100].ID != "severe" {
		t.Fatal("misordered service intervals across category pages")
	}
}
