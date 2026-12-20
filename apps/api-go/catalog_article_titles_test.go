package main

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"
)

func TestCatalogTitleMentionsFollowExactSourceLocations(t *testing.T) {
	const target = "11111111-1111-4111-8111-111111111111"
	const source = `{"blocks":[
		{"type":"paragraph","block_id":"intro","text":"See Pump Cover Removal."},
		{"type":"callout","block_id":"warning","text":"Consult Pump Cover Removal."},
		{"type":"link","block_id":"link","text":"Pump Cover Removal"},
		{"type":"ordered_list","block_id":"steps","start":3,"items":["See Pump Cover Removal.",{"number":7,"text":"Refer to Pump Cover Removal."}]},
		{"type":"table","block_id":"table","rows":[["Refer to Pump Cover Removal."],{"cells":[{"blocks":[
			{"type":"paragraph","block_id":"cell","text":"See Pump Cover Removal."}]}]}]},
		{"type":"paragraph","block_id":"other","text":"See Idler Adjustment."}
	]}`
	raw := []byte(strings.ReplaceAll(source, "See Pump Cover Removal.", "Refer to the pump cover removal."))
	var stored CatalogDocument
	if err := json.Unmarshal(raw, &stored); err != nil {
		t.Fatal(err)
	}
	calls := 0
	doc := projectStoredCatalogDocument(&stored, raw, catalogArticleLinkProjection{
		resolve: func([]string) map[string]string { t.Fatal("unexpected provider-reference lookup"); return nil },
		titles: func(names []string) (map[string]string, []byte) {
			calls++
			if len(names) != 8 || !slices.Contains(names, "idler adjustment") || !slices.Contains(names, "pump cover removal") {
				t.Fatalf("wrong candidates: %v", names)
			}
			return map[string]string{"pump cover removal": target}, []byte(source)
		},
	})
	if doc == nil || calls != 1 {
		t.Fatal("expected one bounded title lookup")
	}
	assertRetainedPublicLinks(t, doc, target, 7, 7)
	if doc.Blocks[0].ArticleLinks[0].Label != "pump cover removal" ||
		doc.Blocks[2].TargetArticleID != target || *doc.Blocks[3].Start != 3 ||
		doc.Blocks[3].Items[1].(map[string]any)["number"] != float64(7) || len(doc.Blocks[5].ArticleLinks) != 0 {
		t.Fatal("reader changed a procedure's text, target or numbering")
	}
}

func TestCatalogTitleMentionsPreserveDecimalEngineSizes(t *testing.T) {
	const target = "11111111-1111-4111-8111-111111111111"
	const source = `{"blocks":[
		{"type":"paragraph","block_id":"a","text":"Refer to Timing Belt Removal (2.0L). Check the cover."},
		{"type":"paragraph","block_id":"b","text":"See Timing Belt Removal 2.0L. See Idler Adjustment."},
		{"type":"paragraph","block_id":"c","text":"Consult Timing Belt Removal 2.5L."},
		{"type":"paragraph","block_id":"d","text":"See Timing Belt Removal 2.0L before proceeding."},
		{"type":"paragraph","block_id":"e","text":"See Timing Belt Removal.2.0L."}
	]}`
	raw := strings.Replace(source, "2.5L", "2.0L", 1)
	doc := projectCatalogDocument([]byte(raw), catalogArticleLinkProjection{
		titles: func(names []string) (map[string]string, []byte) {
			want := []string{
				"timing belt removal (2.0l)", "timing belt removal 2.0l", "idler adjustment",
				"timing belt removal 2.0l", "timing belt removal 2.0l before proceeding",
			}
			if !slices.Equal(names, want) {
				t.Fatalf("unexpected title candidates: %v", names)
			}
			return map[string]string{"timing belt removal (2.0l)": target, "timing belt removal 2.0l": target}, []byte(source)
		},
	})
	assertRetainedPublicLinks(t, doc, target, 2, 2)
	for i, label := range []string{"Timing Belt Removal (2.0L)", "Timing Belt Removal 2.0L"} {
		links := doc.Blocks[i].ArticleLinks
		if len(links) != 1 || links[0].Label != label {
			t.Fatalf("incorrect referral for %q: %v", label, links)
		}
	}
}

func TestCatalogTitleMentionsDoNotReplaceAuthoredOrAmbiguousLinks(t *testing.T) {
	const target = "11111111-1111-4111-8111-111111111111"
	const source = `{"blocks":[
		{"type":"paragraph","block_id":"a","text":"Refer to Pump Cover Removal."},
		{"type":"paragraph","block_id":"b","text":"Refer to Pump Cover Removal."},
		{"type":"link","block_id":"c","text":"Pump Cover Removal","target_ref_sha256":"invalid"},
		{"type":"paragraph","block_id":"d","text":"Refer to Pump Cover Removal."},
		{"type":"ordered_list","block_id":"e","items":["Open the hood.","See Pump Cover Removal."]},
		{"type":"paragraph","block_id":"f","text":"Inspect Pump Cover Removal."}
	]}`
	raw := strings.Replace(source, `["Open the hood.","See Pump Cover Removal."]`, `["See Pump Cover Removal.","Open the hood."]`, 1)
	raw = strings.Replace(raw, "Refer to Pump Cover Removal.", "Refer to Pump Cover Removal before proceeding.", 1)
	raw = strings.Replace(raw, "Refer to Pump Cover Removal.", "Refer to New Cover Removal.", 1)
	doc := projectCatalogDocument([]byte(raw), catalogArticleLinkProjection{
		inline:  map[string][]retainedCatalogInlineLink{"d": {{itemIndex: -1, label: "Pump Cover Removal", targetHash: authoredLinkTestHash("unavailable")}}},
		resolve: func([]string) map[string]string { return nil },
		titles: func(names []string) (map[string]string, []byte) {
			if len(names) != 3 {
				t.Fatalf("authored or unmarked references included: %v", names)
			}
			return map[string]string{"new cover removal": target, "pump cover removal": target}, []byte(source)
		},
	})
	assertRetainedPublicLinks(t, doc, target, 0, 0)
}

func TestCatalogTitleMentionsRespectAuthoredLookupBudget(t *testing.T) {
	hash := authoredLinkTestHash("authored target")
	raw := `{"blocks":[{"type":"link","text":"Authored target","target_ref_sha256":"` + hash +
		`"},{"type":"paragraph","block_id":"ref","text":"` + strings.Repeat("See Pump Cover. ", maxCatalogArticleLinkTargets) + `"}]}`
	doc := projectCatalogDocument([]byte(raw), catalogArticleLinkProjection{
		resolve: func([]string) map[string]string { return map[string]string{hash: paidTestConfiguration} },
		titles: func([]string) (map[string]string, []byte) {
			t.Fatal("extra title lookup exceeded the article's target budget")
			return nil, nil
		},
	})
	if doc == nil || doc.Blocks[0].TargetArticleID != paidTestConfiguration {
		t.Fatal("authored link missing from over-budget article")
	}
}

func TestPostgresPaidCatalogExactTitleReferrals(t *testing.T) {
	f := paidSetup(t)
	f.grant(0, f.configuration, "US")
	seed := func(configuration, ref, title string) string {
		id := f.seedAuthoredLinkArticle(configuration, f.provider, "", ref)
		f.exec(`UPDATE canonical_articles SET title=$1 WHERE canonical_article_id=$2::uuid`, title, id)
		return id
	}
	const title = "Timing Belt Removal (2.0L)"
	article := seed(f.configuration, "fixture:title-procedure", title)
	seed(f.adjacent, "fixture:other-scope", title)
	seed(f.configuration, "fixture:other-engine", "Timing Belt Removal (2.5L)")
	f.seedAuthoredLinkSource(f.article, `{"schema_version":1,"blocks":[
		{"type":"paragraph","block_id":"ref","text":"Refer to Timing Belt Removal (2.0L)."}]}`)
	read := func(count int) {
		t.Helper()
		var response CatalogArticleResponse
		raw := f.expect(0, "GET", f.path("/"+f.article), "", 200)
		if err := json.Unmarshal(raw, &response); err != nil || response.Article.Document == nil {
			t.Fatal("reader unavailable", err)
		}
		assertRetainedPublicLinks(t, response.Article.Document, article, count, count)
	}
	read(1)
	f.exec(`UPDATE canonical_articles SET takedown_status='takedown' WHERE canonical_article_id=$1::uuid`, article)
	read(0)
	f.exec(`UPDATE canonical_articles SET takedown_status='active' WHERE canonical_article_id=$1::uuid`, article)
	seed(f.configuration, "fixture:ambiguous-title", title)
	read(0)
}
