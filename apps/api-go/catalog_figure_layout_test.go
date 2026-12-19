package main

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCatalogFigureLabelsAreProjectedAndEscaped(t *testing.T) {
	const definition = `{"width":500,"height":250,"labels":[{"left":250,"top":10,"font_size":16,"lines":["A","<marker>"]}]}`
	document := func(layout string) *CatalogDocument {
		return projectCatalogDocument([]byte(`{"schema_version":1,"blocks":[{"type":"image","asset_id":"test-image","figure_layout":`+layout+`}]}`),
			catalogArticleLinkProjection{})
	}
	valid := document(definition)
	block := valid.Blocks[0]
	if block.FigureLayout == nil || block.FigureLayout.Labels[0].Lines[1] != "<marker>" {
		t.Fatalf("layout not retained: %+v", block.FigureLayout)
	}
	html := renderCatalogOrderedSource(valid, []CatalogImage{
		{AssetID: block.AssetID, URL: "/v1/catalog/images/test-image"},
	})
	for _, text := range []string{`style="position:relative;container-type:inline-size`, `left:50.000000%;top:4.000000%;`,
		"A\n&lt;marker&gt;", `src="/v1/catalog/images/test-image"`} {
		if !strings.Contains(html, text) {
			t.Errorf("missing source figure markup %q in %s", text, html)
		}
	}
	for _, invalid := range []string{
		strings.Replace(definition, "\"left\":250", "\"left\":501", 1),
		strings.Replace(definition, "\"top\":10", "\"top\":\"20%;display:none\"", 1),
		strings.Replace(definition, "\"left\":250", "\"left\":250,\"url\":\"https://provider.invalid\"", 1),
	} {
		projected := document(invalid)
		if projected == nil || projected.Blocks[0].FigureLayout != nil {
			t.Errorf("unreadable source or invalid geometry was included: %s", invalid)
		}
	}
}

func TestWorkshopFigureReferencesUseVerifiedAssets(t *testing.T) {
	key := "sources/0123456789abcdef/" + strings.Repeat("a", 64)
	other := "procedure-images/" + strings.Repeat("b", 64)
	placement := CatalogImage{ImageID: "drawing", AssetID: "graphic", StorageKey: key, Status: "available"}
	second := CatalogImage{ImageID: "other", StorageKey: other, Status: "available"}
	original := CatalogArticle{
		Document: &CatalogDocument{Blocks: []CatalogDocumentBlock{{Type: "image", ImageID: "drawing"}}},
		Images:   []CatalogImage{placement, second},
	}
	before := catalogArticleLifecycle(original)
	binding := func(id, object, label string) string {
		return `{"image_id":"` + id + `","asset_id":"graphic","storage_key":"` + object + `","caption":"` + label + `"}`
	}
	// Source and canonical image orders can differ.
	raw := "[" + binding("other", other, "2a") + "," + binding("drawing", key, "AB12ABC123456789") + "]"
	applyWorkshopFigureLabels(original.Images, []byte(raw))
	after := catalogArticleLifecycle(original)
	if after.Images[0].Caption != "Fig. AB12ABC123456789" || after.Images[1].Caption != "Fig. 2a" ||
		*before.ViewRevision == *after.ViewRevision {
		t.Fatal("verified labels must follow their assets and update the reader revision")
	}
	output, err := json.Marshal(after)
	if err != nil || strings.Contains(string(output), key) || !strings.Contains(string(output), `"caption":"Fig. 2a"`) {
		t.Fatal("reader projection must include the caption and omit the object key")
	}
	for _, payload := range []string{
		binding("other", key, "1"),
		binding("drawing", other, "1"),
		binding("drawing", key, "1A") + "," + binding("other", other, "1a"),
		binding("drawing", key, "1") + "," + binding("drawing", key, "2"),
		binding("drawing", key, "123456"),
		binding("drawing", key, "AB12ABC12345678X"),
		binding("drawing", key, "Fig. 1"),
		binding("drawing", key, "1/2"),
		`{"caption":false}`,
	} {
		images := []CatalogImage{placement, second}
		applyWorkshopFigureLabels(images, []byte("["+payload+"]"))
		if images[0].Caption != "" || images[1].Caption != "" {
			t.Errorf("ambiguous or invalid binding produced a caption: %s", payload)
		}
	}
	images := []CatalogImage{placement, second}
	images[0].Caption = "Existing caption"
	images[1].Status = "unavailable"
	applyWorkshopFigureLabels(images, []byte(raw))
	if images[0].Caption != "Existing caption" || images[1].Caption != "" {
		t.Fatal("existing captions and unavailable images should be preserved")
	}
}
