package main

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestSocketEditMatchesOnlyTheCapturedItem(t *testing.T) {
	raw := []byte(`{"blocks":[
		{"type":"paragraph","block_id":"header","text":"Use the proper socket size."},
		{"type":"ordered_list","block_id":"steps","start":4,"items":[
			"Using the correct socket and the torque wrench, tighten the wheel nuts in sequence to 120 N·m.",
			"Use the correct socket.",
			{"text":"Use the proper socket size.","number":9,"blocks":[
				{"type":"paragraph","block_id":"nested","text":"Use the proper socket size."}
			]}
		]},
		{"type":"step","block_id":"protected","text":"Use the proper socket size.","protected_text":"retained"}
	]}`)
	standalone := socketEdit{ItemIndex: -1, Phrase: "the proper socket size", size: "8 mm"}
	tools := map[string]*socketBlock{
		"steps": {edits: []socketEdit{
			{ItemIndex: 0, Phrase: "the correct socket", size: "22 mm", factoryWheelNut: true},
			{ItemIndex: 2, Phrase: standalone.Phrase, size: "5/8 in"},
		}},
		"nested":    {edits: []socketEdit{standalone}},
		"protected": {edits: []socketEdit{standalone}},
	}
	view := projectCatalogReaderDocument(raw, catalogArticleLinkProjection{}, tools)
	if view == nil || len(view.Blocks) != 3 {
		t.Fatal("lost document")
	}
	list := view.Blocks[1]
	if list.Start == nil || *list.Start != 4 || list.Items[0] != "Use a 22 mm socket for standard factory wheel nuts. With a torque wrench, tighten the wheel nuts in sequence to 120 N·m." ||
		list.Items[1] != "Use the correct socket." {
		t.Fatalf("wrong list projection: %+v", list)
	}
	result, _ := json.Marshal(view)
	if !strings.Contains(string(result), "Use an 8 mm socket.") || !strings.Contains(string(result), "Use a 5/8 in socket.") ||
		strings.Count(string(result), "Use the proper socket size.") != 2 || strings.Contains(string(result), "protected_text") {
		t.Fatalf("wrong nested or protected projection: %s", result)
	}
	original := projectCatalogDocument(raw, catalogArticleLinkProjection{})
	before := catalogArticleLifecycle(CatalogArticle{Document: original})
	after := catalogArticleLifecycle(CatalogArticle{Document: view})
	if *before.ViewRevision == *after.ViewRevision || strings.Contains(original.Blocks[1].Items[0].(string), "22 mm") {
		t.Fatal("reader and source projections must be independent")
	}
}

func TestSocketEditSkipsAmbiguousOrChangedText(t *testing.T) {
	edit := socketEdit{ItemIndex: -1, Phrase: "the proper socket size", size: "17 mm"}
	for _, text := range []string{"Use a 21 mm socket.", "Use the correct socket.", "Use the proper socket size with a spare socket."} {
		if edit.replace(text) != text {
			t.Fatal("overwrote different wording")
		}
	}
	raw := []byte(`{"blocks":[
		{"type":"paragraph","block_id":"duplicate","text":"Use the proper socket size."},
		{"type":"paragraph","block_id":"duplicate","text":"Use the proper socket size."}
	]}`)
	view := projectCatalogReaderDocument(raw, catalogArticleLinkProjection{}, map[string]*socketBlock{
		"duplicate": {edits: []socketEdit{edit}},
	})
	for _, block := range view.Blocks {
		if block.Text != "Use the proper socket size." {
			t.Fatal("ambiguous block was edited")
		}
	}
}
