package main

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
)

func workshopPDFPanelFixture(image bool) (*CatalogDocument, workshopPDFPanel) {
	doc := &CatalogDocument{}
	add := func(role, text string) {
		n := len(doc.Blocks)
		block := CatalogDocumentBlock{Type: workshopRoles[role], Text: text, BlockID: fmt.Sprintf("block-%d", n), SourceOrder: n + 1, EvidenceIDs: []string{"source"}}
		if role == "section" {
			block.Level = 2
		}
		doc.Blocks = append(doc.Blocks, block)
		doc.WorkshopLayout = append(doc.WorkshopLayout, role)
	}
	add("summary", "Overview.")
	doc.Blocks[0].BlockID = "full-prose:introduction:sample"
	if image {
		add("diagram", "")
		doc.Blocks[1].AssetID = "banner"
	}
	add("section", "Service update")
	add("section", "Connector")
	first := len(doc.Blocks)
	add("reading", "Vehicle A")
	add("reading", "Vehicle B")
	add("notice", "Keep the cover in place.")
	second := len(doc.Blocks)
	add("reading", "Check the illustration.")
	doc.Blocks[second].ArticleLinks = []CatalogArticleLink{{Label: "illustration", TargetArticleID: "other"}}
	add("reading", "Check the connector.")
	start := len(doc.Blocks)
	add("reading", "BULLETIN NUMBER:")
	add("section", "AA25-M-001B")
	add("reading", "ISSUE DATE:")
	add("section", "MAY 2025")
	add("reading", "GROUP:")
	add("section", "ELECTRICAL")
	add("section", "Affected vehicles")
	add("section", "Inspection")
	add("section", "IMPORTANT")
	add("reading", "INFOR\u00adMATION FOR:")
	add("reading", "\uf0fc PARTS, SERVICE")
	add("reading", "\uf0fc TECHNICIAN")
	doc.Blocks[start+11].EvidenceIDs = []string{"source", "audience"}
	add("reading", "Inspect the housing.")
	add("diagram", "")
	doc.Blocks[len(doc.Blocks)-1].AssetID = "connector"
	var ids []string
	for _, b := range doc.Blocks {
		ids = append(ids, b.BlockID)
	}
	return doc, workshopPDFPanel{
		Version: 1, SourceRevisionID: "source-revision", BlockIDsSHA256: fmt.Sprintf("%x", sha256.Sum256([]byte(strings.Join(ids, "\n")))),
		PanelStart: start, RecipientCount: 2, HeadingBefore: []int{first, second},
	}
}

func TestWorkshopPDFPanelReordersMeasuredFields(t *testing.T) {
	for _, image := range []bool{false, true} {
		doc, panel := workshopPDFPanelFixture(image)
		before := catalogArticleLifecycle(CatalogArticle{Document: doc})
		original := doc.Blocks
		raw, err := json.Marshal(panel)
		if err != nil {
			t.Fatal(err)
		}
		applyWorkshopPDFPanel(doc, &panel.SourceRevisionID, raw)
		after := catalogArticleLifecycle(CatalogArticle{Document: doc})
		if *before.ViewRevision == *after.ViewRevision {
			t.Fatal("reader revision did not change")
		}
		want := []string{"Overview.", "BULLETIN NUMBER: AA25-M-001B", "ISSUE DATE: MAY 2025", "GROUP: ELECTRICAL",
			"IMPORTANT INFORMATION FOR: ✓ PARTS, SERVICE ✓ TECHNICIAN", "Service update", "Connector",
			"Affected vehicles", "Vehicle A", "Vehicle B", "Keep the cover in place.", "Inspection",
			"Check the illustration.", "Check the connector.", "Inspect the housing.", ""}
		roles := strings.Fields("summary reading reading reading reading section section section reading reading notice section reading reading reading diagram")
		body := 1
		if image {
			want = slices.Insert(want, 1, "")
			roles = slices.Insert(roles, 1, "diagram")
			body++
		}
		if !slices.Equal(doc.WorkshopLayout, roles) || len(doc.Blocks) != len(want) {
			t.Fatalf("wrong roles or block count: %v", doc.WorkshopLayout)
		}
		for i, b := range doc.Blocks {
			if b.Text != want[i] || b.SourceOrder != i+1 || b.Type != workshopRoles[roles[i]] {
				t.Fatalf("unexpected block %d: %+v", i, b)
			}
		}
		if !reflect.DeepEqual(doc.Blocks[:body], original[:body]) || doc.Blocks[body].BlockID != original[panel.PanelStart].BlockID ||
			!slices.Equal(doc.Blocks[body+3].EvidenceIDs, []string{"source", "audience"}) ||
			doc.Blocks[body+6].BlockID != original[panel.PanelStart+6].BlockID ||
			!reflect.DeepEqual(doc.Blocks[body+11].ArticleLinks, original[panel.HeadingBefore[1]].ArticleLinks) ||
			doc.Blocks[len(doc.Blocks)-1].AssetID != "connector" || original[panel.PanelStart].Text != "BULLETIN NUMBER:" {
			t.Fatal("lost original IDs, evidence, links, or image bindings")
		}
	}
}

func TestWorkshopPDFPanelRejectsStaleOrAmbiguousMeasurements(t *testing.T) {
	for name, change := range map[string]func(*CatalogDocument, *workshopPDFPanel){
		"wrong source":        func(_ *CatalogDocument, p *workshopPDFPanel) { p.SourceRevisionID = "other" },
		"wrong version":       func(_ *CatalogDocument, p *workshopPDFPanel) { p.Version++ },
		"different tail":      func(d *CatalogDocument, p *workshopPDFPanel) { d.Blocks[len(d.Blocks)-1].BlockID = "different" },
		"bad source order":    func(d *CatalogDocument, p *workshopPDFPanel) { d.Blocks[2].SourceOrder++ },
		"missing layout":      func(d *CatalogDocument, p *workshopPDFPanel) { d.WorkshopLayout = nil },
		"unknown role":        func(d *CatalogDocument, p *workshopPDFPanel) { d.WorkshopLayout[p.PanelStart+6] = "" },
		"truncated":           func(d *CatalogDocument, p *workshopPDFPanel) { p.PanelStart = len(d.Blocks) },
		"negative range":      func(d *CatalogDocument, p *workshopPDFPanel) { p.PanelStart = -1 },
		"bad recipient count": func(d *CatalogDocument, p *workshopPDFPanel) { p.RecipientCount = 13 },
		"wrong check": func(d *CatalogDocument, p *workshopPDFPanel) {
			d.Blocks[p.PanelStart+10].Text = "Unrelated instruction."
		},
		"missing colon":      func(d *CatalogDocument, p *workshopPDFPanel) { d.Blocks[p.PanelStart].Text = "LABEL" },
		"labels with links":  func(d *CatalogDocument, p *workshopPDFPanel) { d.Blocks[p.PanelStart+8].Href = "#target" },
		"labels with images": func(d *CatalogDocument, p *workshopPDFPanel) { d.Blocks[p.PanelStart+1].Images = []CatalogImage{{}} },
		"unknown heading":    func(d *CatalogDocument, p *workshopPDFPanel) { d.Blocks[p.PanelStart+6].Level = 3 },
		"missing heading":    func(d *CatalogDocument, p *workshopPDFPanel) { p.HeadingBefore = p.HeadingBefore[:1] },
		"same destination":   func(d *CatalogDocument, p *workshopPDFPanel) { p.HeadingBefore[1] = p.HeadingBefore[0] },
		"past body":          func(d *CatalogDocument, p *workshopPDFPanel) { p.HeadingBefore[1] = p.PanelStart },
		"before banner":      func(d *CatalogDocument, p *workshopPDFPanel) { p.HeadingBefore[0] = 1 },
		"before notice":      func(d *CatalogDocument, p *workshopPDFPanel) { p.HeadingBefore[1]-- },
	} {
		t.Run(name, func(t *testing.T) {
			doc, panel := workshopPDFPanelFixture(true)
			source := panel.SourceRevisionID
			change(doc, &panel)
			raw, err := json.Marshal(panel)
			if err != nil {
				t.Fatal(err)
			}
			before, _ := json.Marshal(doc)
			applyWorkshopPDFPanel(doc, &source, raw)
			after, _ := json.Marshal(doc)
			if string(before) != string(after) {
				t.Fatal("invalid measurement changed the document")
			}
		})
	}
}
