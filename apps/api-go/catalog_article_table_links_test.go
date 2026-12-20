package main

import (
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

func catalogTableSlot(text, label string) map[string]any {
	return map[string]any{
		"block_id": "circuits", "table_row": 1, "item_index": 1,
		"cell_sha256": authoredLinkTestHash(text), "label": label, "label_sha256": authoredLinkTestHash(label),
		"authored_id_sha256": authoredLinkTestHash("path-" + label), "target_ref_sha256": authoredLinkTestHash("ref-" + label),
	}
}

func decodeCatalogTableTestSlots(t *testing.T, slots ...map[string]any) map[string][]retainedCatalogInlineLink {
	t.Helper()
	raw, err := json.Marshal(map[string]any{"authored_inline_article_links": slots})
	if err != nil {
		t.Fatal(err)
	}
	return decodeBanktwoAuthoredLinkSlots(raw)
}

func TestCatalogTableLinksKeepExactCircuitCell(t *testing.T) {
	const text = "101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111, 112, 113"
	const titleTarget = "11111111-1111-4111-8111-111111111111"
	var slots []map[string]any
	var want []any
	targets := map[string]string{}
	for i, label := range strings.Split(text, ", ") {
		if label == "106" {
			continue
		}
		slot := catalogTableSlot(text, label)
		target := fmt.Sprintf("12345678-1234-4123-8123-%012d", i)
		targets[slot["target_ref_sha256"].(string)] = target
		slots = append(slots, slot)
		want = append(want, map[string]any{"label": label, "target_article_id": target})
	}
	for _, row := range []string{`["Main",%[1]q]`, `{"cells":["Main",{"text":%[1]q,"colspan":2,"images":[]}]}`} {
		raw := []byte(fmt.Sprintf(`{"schema_version":1,"blocks":[
			{"block_id":"circuits","type":"table","rows":[
				[{"table_header":true,"text":"Harness"},{"table_header":true,"text":"Circuits"}],
				`+row+`,
				[%[1]q,"See Fuse Inspection."]
			]}
		]}`, text))
		var stored CatalogDocument
		if err := json.Unmarshal(raw, &stored); err != nil {
			t.Fatal(err)
		}
		doc := projectStoredCatalogDocument(&stored, raw, catalogArticleLinkProjection{
			inline: decodeCatalogTableTestSlots(t, slots...),
			resolve: func(hashes []string) map[string]string {
				if len(hashes) != 12 {
					t.Fatalf("unexpected target count %d", len(hashes))
				}
				return targets
			},
			titles: func(labels []string) (map[string]string, []byte) {
				return map[string]string{"fuse inspection": titleTarget}, raw
			},
		})
		assertRetainedPublicLinks(t, doc, titleTarget, 1, 13)
		rows := doc.Blocks[0].Rows
		cell := rows[1][1].(map[string]any)
		if cell["text"] != text || !reflect.DeepEqual(cell["article_links"], want) || rows[2][0] != text ||
			rows[1][0] != "Main" || strings.Contains(row, "colspan") && cell["colspan"] != float64(2) {
			t.Fatalf("changed table text, placement, layout or targets: %v", rows)
		}
		wire, _ := json.Marshal(doc)
		for _, key := range []string{"table_row", "item_index", "cell_sha256", "authored_inline_article_links"} {
			if strings.Contains(string(wire), key) {
				t.Fatalf("private slot metadata exposed: %s", key)
			}
		}
	}
}

func TestCatalogTableLinksRequireExactDataCell(t *testing.T) {
	const target = "11111111-1111-4111-8111-111111111111"
	resolve := func(hashes []string) map[string]string {
		return map[string]string{authoredLinkTestHash("ref-101"): target}
	}
	for _, tc := range []struct{ name, text, block string }{
		{"header", "101, 102", `"type":"table","rows":[[],["",{"table_header":true,"text":"101, 102"}]]`},
		{"wrong row", "101, 102", `"type":"table","rows":[["","101, 102"],["","103, 104"]]`},
		{"wrong column", "101, 102", `"type":"table","rows":[[],["101, 102","103, 104"]]`},
		{"no such row", "101, 102", `"type":"table","columns":["","101, 102"]`},
		{"changed spacing", "101, 102", `"type":"table","rows":[[],["","101,  102"]]`},
		{"repeated", "101, 101", `"type":"table","rows":[[],["","101, 101"]]`},
		{"substring", "1010, 102", `"type":"table","rows":[[],["","1010, 102"]]`},
		{"wrong block", "101, 102", `"type":"ordered_list","items":["","101, 102"]`},
		{"duplicate block", "101, 102", `"type":"table","rows":[[],["","101, 102"]]},{"block_id":"circuits","type":"paragraph","text":"Other"`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			raw := []byte(`{"blocks":[{"block_id":"circuits",` + tc.block + `}]}`)
			doc := projectCatalogDocument(raw, catalogArticleLinkProjection{
				inline: decodeCatalogTableTestSlots(t, catalogTableSlot(tc.text, "101")), resolve: resolve,
			})
			if doc == nil {
				t.Fatal("lost article")
			}
			assertRetainedPublicLinks(t, doc, target, 0, 0)
		})
	}
}

func TestCatalogTableLinksRequireDistinctDecimalNumbers(t *testing.T) {
	const target = "11111111-1111-4111-8111-111111111111"
	for _, tc := range []struct {
		text, label string
		want        int
	}{
		{"101 ,   102,103", "101", 1},
		{"10, 101, 102", "10", 1},
		{"101, 10, 102", "10", 1},
		{"101", "101", 0},
		{"101, 102, 102", "101", 0},
		{"101, See 102", "101", 0},
		{"101, １０２", "101", 0},
		{"101, 102 V", "101", 0},
		{"101; 102", "101", 0},
		{"101,\t102", "101", 0},
		{"101, 102 ", "101", 0},
		{" 101, 102", "101", 0},
		{"101,,102", "101", 0},
		{"101, 102, 103", "101, 102", 0},
		{"101, 102, 103", "102,", 0},
	} {
		t.Run(tc.text+" / "+tc.label, func(t *testing.T) {
			raw := []byte(fmt.Sprintf(`{"blocks":[{"type":"table","block_id":"circuits","rows":[[],["",%q]]}]}`, tc.text))
			doc := projectCatalogDocument(raw, catalogArticleLinkProjection{
				inline: decodeCatalogTableTestSlots(t, catalogTableSlot(tc.text, tc.label)),
				resolve: func([]string) map[string]string {
					return map[string]string{authoredLinkTestHash("ref-" + tc.label): target}
				},
			})
			assertRetainedPublicLinks(t, doc, target, tc.want, tc.want)
		})
	}
}

func TestCatalogTableLinksRequireReferralForFirstRow(t *testing.T) {
	const target = "11111111-1111-4111-8111-111111111111"
	const text = "101, 10, 102"
	slot := catalogTableSlot(text, "101")
	slot["table_row"] = 0
	slot["item_index"] = 0
	encoded, err := json.Marshal(slot)
	if err != nil {
		t.Fatal(err)
	}
	raw := []byte(fmt.Sprintf(`{"blocks":[{"type":"table","block_id":"circuits","rows":[[%q]]}],
        "authored_inline_article_links":[%s]}`, text, encoded))
	links := catalogArticleLinkProjection{resolve: func([]string) map[string]string {
		return map[string]string{authoredLinkTestHash("ref-101"): target, authoredLinkTestHash("ref-10"): target}
	}}
	assertRetainedPublicLinks(t, projectCatalogDocument(raw, links), target, 0, 0)
	short := catalogTableSlot(text, "10")
	short["table_row"] = 0
	short["item_index"] = 0
	links.inline = decodeCatalogTableTestSlots(t, slot, short)
	assertRetainedPublicLinks(t, projectCatalogDocument(raw, links), target, 2, 2)
}

func TestCatalogTableLinksRejectInvalidBindings(t *testing.T) {
	for _, tc := range []struct {
		key   string
		value any
	}{
		{"table_row", nil}, {"table_row", false}, {"table_row", -1}, {"table_row", 0.5},
		{"item_index", -1}, {"item_index", nil}, {"item_index", float64(1 << 31)},
		{"cell_sha256", nil}, {"cell_sha256", strings.Repeat("A", 64)}, {"cell_sha256", false},
		{"label_sha256", "wrong"}, {"target_ref_sha256", "wrong"}, {"authored_id_sha256", "wrong"},
	} {
		slot := catalogTableSlot("101, 102", "101")
		if tc.value == nil {
			delete(slot, tc.key)
		} else {
			slot[tc.key] = tc.value
		}
		if len(decodeCatalogTableTestSlots(t, slot)) != 0 {
			t.Errorf("accepted %s=%v", tc.key, tc.value)
		}
	}
	oversized := make([]map[string]any, maxCatalogArticleLinkTargets+1)
	for i := range oversized {
		oversized[i] = catalogTableSlot("101, 102", "101")
	}
	if len(decodeCatalogTableTestSlots(t, oversized...)) != 0 {
		t.Fatal("accepted oversized table bindings")
	}
}

func TestCatalogTableLinksSuppressConflictsAndUnavailableTargets(t *testing.T) {
	const text = "101, 102, 103, 104, 105"
	const target = "11111111-1111-4111-8111-111111111111"
	first := catalogTableSlot(text, "101")
	conflict := catalogTableSlot(text, "101")
	conflict["target_ref_sha256"] = authoredLinkTestHash("other")
	last := catalogTableSlot(text, "105")
	raw := []byte(fmt.Sprintf(`{"blocks":[{"type":"table","block_id":"circuits","rows":[[],["",%q]]}]}`, text))
	doc := projectCatalogDocument(raw, catalogArticleLinkProjection{
		inline: decodeCatalogTableTestSlots(t, first, conflict, catalogTableSlot(text, "102"), catalogTableSlot(text, "103"),
			catalogTableSlot(text, "103, 104"), last, last),
		resolve: func([]string) map[string]string {
			return map[string]string{authoredLinkTestHash("ref-101"): target, authoredLinkTestHash("ref-103"): target,
				authoredLinkTestHash("ref-103, 104"): target, authoredLinkTestHash("ref-105"): target}
		},
	})
	assertRetainedPublicLinks(t, doc, target, 1, 1)
	links := doc.Blocks[0].Rows[1][1].(map[string]any)["article_links"].([]any)
	if links[0].(map[string]any)["label"] != "105" {
		t.Fatal("wrong surviving link")
	}
}
