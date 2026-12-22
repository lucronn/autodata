package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

const universalArticleFixture = `{
	"schema_version":"1.0","doc_type":"diagnostic","title":"Sensor inspection","summary":null,
	"applicability":{"years":null,"makes_models":[],"engines":[],"transmissions":[],"drivetrains":[],"vin_ranges":[],"exclusions":null},
	"identifiers":{"dtcs":["U0100"],"bulletin_number":null,"system_category":"Electrical","subsystems":[]},
	"safety_and_alerts":[{"severity":"warning","scope":"testing","text":"Keep clear of the fan."}],
	"prerequisites":[],
	"tools_and_materials":{"special_tools":[],"standard_tools":["Meter"],"consumables":[],"one_time_use_parts":[]},
	"specifications":{"torque":[],"electrical_and_testing":[{"parameter":"Signal","expected_value":"5 V","conditions":null}],"mechanical_and_fluids":[]},
	"tsb_context":{"customer_concern":null,"root_cause":null,"affected_parts":[]},
	"system_theory":[],
	"diagnostic_workflows":[{"heading":"Check","setup":null,"decision_notes":[],"steps":[
		{"step":1,"action":"Check the signal.","expected_normal":"5 V","if_abnormal":"Inspect the harness.","media_ref":"meter"}]}],
	"pinouts_and_circuits":[],
	"service_procedures":[{"phase":null,"heading":null,"steps":[
		{"step":1,"action":"Refit the cover.","inline_specs":[],"tool_refs":[],"caution":null,"media_ref":null}]}],
	"post_service_verification":[],
	"media":[{"ref_id":"meter","media_type":null,"caption":"Meter","callouts":[]}]
}`

func universalDocumentFixture() *CatalogDocument {
	return &CatalogDocument{SchemaVersion: 1, NormalizationVersion: "ordered-article-v1",
		Blocks: []CatalogDocumentBlock{
			{Type: "paragraph", Text: "Check the signal.", BlockID: "check"},
			{Type: "image", ImageID: "image1", Status: "available", BlockID: "meter"},
		}}
}

func TestWorkshopUniversalArticleBindsReaderRevision(t *testing.T) {
	doc := universalDocumentFixture()
	before := catalogArticleLifecycle(CatalogArticle{Document: doc})
	doc.applyUniversalArticle([]byte(universalArticleFixture))
	after := catalogArticleLifecycle(CatalogArticle{Document: doc})
	if *before.ViewRevision == *after.ViewRevision {
		t.Fatal("structured article did not invalidate the previous reader revision")
	}
	raw, err := json.Marshal(after)
	if err != nil || !bytes.Contains(raw, []byte(`"universal_article":{"schema_version":"1.0"`)) ||
		!bytes.Contains(raw, []byte(`"expected_value":"5 V"`)) || !bytes.Contains(raw, []byte(`"blocks":[`)) {
		t.Fatal("expected both reader projections with unchanged technical values")
	}
	// Even a well-formed supplier object cannot substitute for the checkpoint.
	supplied, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	legacy := publicCatalogArticle(CatalogArticle{Document: doc})
	if doc.UniversalArticle == nil {
		t.Fatal("projecting a legacy entry changed the original")
	}
	for _, projected := range []*CatalogDocument{legacy.Document, publicCatalogDocument(doc), projectCatalogDocument(supplied, catalogArticleLinkProjection{})} {
		if projected == nil || projected.UniversalArticle != nil || len(projected.Blocks) != 2 {
			t.Fatal("supplier JSON replaced the bound reader projection")
		}
	}
}

func TestWorkshopUniversalArticleRejectsMalformedData(t *testing.T) {
	for name, change := range map[string][2]string{
		"version":                {`"1.0"`, `"2.0"`},
		"missing field":          {`"summary":null,`, ""},
		"document type":          {`"diagnostic"`, `"internal"`},
		"nested metadata":        {`"dtcs":`, `"job_id":"private","dtcs":`},
		"unknown safety level":   {`"warning"`, `"notice"`},
		"external resource":      {`"Meter"`, `"https://supplier.invalid/image"`},
		"wrong unit type":        {`"expected_value":"5 V"`, `"expected_value":5`},
		"step number":            {`"step":1`, `"step":1.5`},
		"dangling media":         {`"media_ref":"meter"`, `"media_ref":"other"`},
		"asset instead of block": {`"ref_id":"meter"`, `"ref_id":"image1"`},
		"non-image block":        {`"ref_id":"meter"`, `"ref_id":"check"`},
	} {
		t.Run(name, func(t *testing.T) {
			doc := universalDocumentFixture()
			doc.UniversalArticle = []byte(universalArticleFixture)
			doc.applyUniversalArticle([]byte(strings.Replace(universalArticleFixture, change[0], change[1], 1)))
			if doc.UniversalArticle != nil || len(doc.Blocks) != 2 {
				t.Fatal("expected the ordered fallback only")
			}
		})
	}
	doc := universalDocumentFixture()
	doc.Blocks = append(doc.Blocks, doc.Blocks[1])
	doc.applyUniversalArticle([]byte(universalArticleFixture))
	if doc.UniversalArticle != nil {
		t.Fatal("accepted ambiguous image reference")
	}
}
