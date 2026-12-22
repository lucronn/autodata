package main

import (
	"encoding/json"
	"regexp"
	"strconv"
	"strings"
)

// A job can outlive a refresh. Only apply its layout to the exact published
// revision it measured. Never trust layout instructions in supplier JSON.
const workshopReaderJobSQL = `LEFT JOIN source_fetch_jobs reader_job
    ON reader_job.source_fetch_job_id=a.current_job_id
      AND reader_job.canonical_article_id=a.canonical_article_id
      AND reader_job.source_revision_id=view_row.source_revision_id
      AND reader_job.status='completed' AND view_row.content_origin='canonical'`

const workshopLayoutSQL = `CASE WHEN reader_job.checkpoint #>> '{workshop_quality,version}'='1'
    AND reader_job.checkpoint #>> '{workshop_quality,revision_id}'=view_row.canonical_revision_id::text
    THEN reader_job.checkpoint #> '{workshop_quality,layout}' END`

// A record or reference number can be a service instruction. Fetch the first
// original block only for a plausible rewrite in this exact published revision.
const workshopDocumentLabelPattern = `^(Record identifier|Record number|Reference number|Article identifier|Identification number): ([0-9]+)[.]?$`
const workshopDocumentLabelSQL = `CASE WHEN $5 AND view_row.content_origin='canonical' AND view_row.takedown_status='active'
    AND view_row.availability='available' AND view_row.source_revision_id=a.current_source_revision_id
    AND view_row.document #>> '{blocks,1,text}' ~ '` + workshopDocumentLabelPattern + `'
    AND NOT ((view_row.document #> '{blocks,1}') ?| ARRAY['protected_text','href','target_ref_sha256','target_article_id','article_links'])
    THEN (
        SELECT r.normalized_source_document #> '{blocks,0}'
        FROM canonical_article_revisions r
        WHERE r.canonical_article_revision_id=view_row.canonical_revision_id AND r.canonical_article_id=a.canonical_article_id
          AND r.source_revision_id=view_row.source_revision_id AND r.status='published'
          AND NOT ((r.normalized_source_document #> '{blocks,0}') ?| ARRAY['protected_text','href','target_ref_sha256','target_article_id','article_links'])
    ) END`

var workshopDocumentLabel = regexp.MustCompile(workshopDocumentLabelPattern)

// Restore the recognized publication marker in the reader projection only.
// Keeping the block in place preserves layout indices and the empty-body fallback.
func restoreWorkshopDocumentLabel(doc *CatalogDocument, raw []byte) {
	if len(raw) == 0 || doc == nil || len(doc.Blocks) < 3 {
		return
	}
	intro, label := &doc.Blocks[0], &doc.Blocks[1]
	if intro.Type != "paragraph" || intro.SourceOrder != 1 || !strings.HasPrefix(intro.BlockID, "full-prose:introduction:") ||
		label.SourceOrder != 2 || label.BlockID == "" {
		return
	}
	plain := func(block *CatalogDocumentBlock) bool {
		return block.Type == "paragraph" && block.Label == "" && block.Caption == "" && block.Href == "" &&
			block.TargetArticleID == "" && len(block.ArticleLinks) == 0 && len(block.Images) == 0 &&
			block.AssetID == "" && block.ImageID == ""
	}
	var source CatalogDocumentBlock
	if !plain(label) || json.Unmarshal(raw, &source) != nil || !plain(&source) ||
		source.SourceOrder != 1 || source.BlockID != label.BlockID {
		return
	}
	if match := workshopDocumentLabel.FindStringSubmatch(label.Text); match != nil && source.Text == "Document ID: "+match[2] {
		label.Text = source.Text
		doc.UniversalArticle = nil
	}
}

var workshopRoles = map[string]string{
	"section": "heading", "reading": "paragraph", "summary": "paragraph",
	"instruction": "step", "notice": "callout", "sequence": "ordered_list",
	"checklist": "unordered_list", "reference": "link", "grid": "table", "diagram": "image",
}

func (doc *CatalogDocument) applyWorkshopLayout(layout []string) {
	if doc == nil || len(layout) != len(doc.Blocks) {
		return
	}
	for i, role := range layout {
		if role == "" {
			continue
		}
		kind, ok := workshopRoles[role]
		if !ok || kind != doc.Blocks[i].Type || (role == "summary" && i != 0) {
			return
		}
	}
	doc.WorkshopLayout = layout
}

// Scores are private to administrators. The reader only receives the
// validated array of presentation roles.
type workshopQuality struct {
	Version    int      `json:"version"`
	Minimum    int      `json:"minimum"`
	NewPhrases int      `json:"new_phrases"`
	Phrases    int      `json:"phrases"`
	Formatted  int      `json:"formatted"`
	Blocks     int      `json:"blocks"`
	Layout     []string `json:"layout,omitempty"`
	// Whole-article scores have neither array. An empty array means
	// every independently checked field or passage passed.
	FieldsBelowMinimum   []string `json:"fields_below_minimum"`
	PassagesBelowMinimum []string `json:"passages_below_minimum,omitzero"`
}

var workshopProseField = regexp.MustCompile(`^(summary|safety_and_alerts/[0-9]+/text|system_theory/[0-9]+/points/[0-9]+|(service_procedures|diagnostic_workflows)/[0-9]+/steps/[0-9]+/action|tsb_context/(customer_concern|root_cause|affected_parts/[0-9]+/description))$`)

// Ordered prose can nest blocks in list items or table cells. Keep
// indices canonical and small enough for exact one-based browser labels.
const passageIndex = `(?:0|[1-9][0-9]{0,14})`
const passageItem = `/items/` + passageIndex
const passageCell = `/rows/` + passageIndex + `/(?:cells/)?` + passageIndex

var workshopPassage = regexp.MustCompile(`^/blocks/(` + passageIndex + `)` +
	`(?:(?:` + passageItem + `|` + passageCell + `)/blocks/` + passageIndex + `)*` +
	`(?:/text|` + passageItem + `(?:/text)?)$`)

func readWorkshopQuality(raw []byte, doc *CatalogDocument) *workshopQuality {
	var score workshopQuality
	if json.Unmarshal(raw, &score) != nil || score.Version != 1 || score.Minimum != 90 ||
		score.NewPhrases < 0 || score.NewPhrases > score.Phrases ||
		score.Blocks < 1 || score.Formatted < 0 || score.Formatted > score.Blocks {
		return nil
	}
	if score.FieldsBelowMinimum != nil && score.PassagesBelowMinimum != nil {
		return nil
	}
	for _, path := range score.PassagesBelowMinimum {
		match := workshopPassage.FindStringSubmatch(path)
		if match == nil {
			return nil
		}
		block, err := strconv.Atoi(match[1])
		if err != nil || block >= score.Blocks {
			return nil
		}
	}
	for _, field := range score.FieldsBelowMinimum {
		if !workshopProseField.MatchString(field) {
			return nil
		}
	}
	if doc == nil {
		// An unpublished draft on hold has metrics, but no public layout.
		score.Layout = nil
		return &score
	}
	doc.applyWorkshopLayout(score.Layout)
	if len(doc.WorkshopLayout) == 0 {
		return nil
	}
	return &score
}
