package main

import "encoding/json"

// A job can outlive a refresh. Only apply its layout to the exact published
// revision it measured. Never trust layout instructions in supplier JSON.
const workshopLayoutSQL = `(
    SELECT j.checkpoint #> '{workshop_quality,layout}'
    FROM source_fetch_jobs j
    WHERE j.source_fetch_job_id=a.current_job_id AND j.canonical_article_id=a.canonical_article_id
      AND j.source_revision_id=view_row.source_revision_id AND j.status='completed'
      AND j.checkpoint #>> '{workshop_quality,version}'='1'
      AND j.checkpoint #>> '{workshop_quality,revision_id}'=view_row.canonical_revision_id::text
      AND view_row.content_origin='canonical'
)`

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
}

func readWorkshopQuality(raw []byte, doc *CatalogDocument) *workshopQuality {
	var score workshopQuality
	if json.Unmarshal(raw, &score) != nil || score.Version != 1 || score.Minimum != 90 ||
		score.NewPhrases < 0 || score.NewPhrases > score.Phrases ||
		score.Blocks < 1 || score.Formatted < 0 || score.Formatted > score.Blocks {
		return nil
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
