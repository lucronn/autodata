package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"regexp"
	"slices"
	"strings"
)

// The retained PDF's measured order belongs to one published revision. The
// artifact stores positions only. All displayed words come from the reader.
const workshopPDFPanelSQL = `CASE WHEN $5 AND view_row.content_origin='canonical'
    AND view_row.takedown_status='active' AND view_row.availability='available'
    AND view_row.canonical_revision_id=a.current_canonical_revision_id
    AND view_row.source_revision_id=a.current_source_revision_id THEN (
        SELECT body.metadata->'workshop_pdf_panels'->(view_row.canonical_revision_id::text)
        FROM source_artifacts body
        JOIN canonical_article_source_revisions sr ON sr.body_source_snapshot_id=body.source_snapshot_id
        JOIN canonical_article_revisions r ON r.canonical_article_id=sr.canonical_article_id
            AND r.source_revision_id=sr.source_revision_id AND r.status='published'
        WHERE body.source_snapshot_id=view_row.source_snapshot_id AND body.content_sha256=view_row.source_content_sha256
            AND body.extraction_status<>'quarantined' AND body.metadata ? 'workshop_pdf_panels'
            AND sr.source_revision_id=view_row.source_revision_id AND sr.canonical_article_id=a.canonical_article_id
            AND r.canonical_article_revision_id=view_row.canonical_revision_id
    ) END`

type workshopPDFPanel struct {
	Version          int    `json:"version"`
	SourceRevisionID string `json:"source_revision_id"`
	BlockIDsSHA256   string `json:"block_ids_sha256"`
	PanelStart       int    `json:"panel_start"`
	RecipientCount   int    `json:"recipient_count"`
	HeadingBefore    []int  `json:"heading_before"`
}

var workshopPDFLabel = regexp.MustCompile(`^[A-Z][A-Z ]*:$`)

// In the original stream the right column contains three label/value pairs,
// followed by two delayed headings and the left column's audience notice.
func validWorkshopPDFFields(fields []CatalogDocumentBlock) bool {
	for i, block := range fields {
		if strings.TrimSpace(block.Text) == "" || block.Caption != "" || block.Label != "" ||
			block.Href != "" || block.TargetArticleID != "" || len(block.ArticleLinks) != 0 ||
			block.AssetID != "" || block.ImageID != "" || len(block.Images) != 0 ||
			block.Number != 0 || block.Start != nil || len(block.Items) != 0 || len(block.Rows) != 0 ||
			len(block.Columns) != 0 || block.FigureLayout != nil || block.SourceLocator != "" ||
			block.Alt != "" || block.Status != "" || block.UnavailableReason != "" {
			return false
		}
		switch i {
		case 0, 2, 4, 9:
			if block.Type != "paragraph" || !workshopPDFLabel.MatchString(strings.ReplaceAll(block.Text, "\u00ad", "")) {
				return false
			}
		case 1, 3, 5, 6, 7, 8:
			if block.Type != "heading" || block.Level != 2 {
				return false
			}
		default:
			recipient, ok := strings.CutPrefix(block.Text, "\uf0fc ")
			if block.Type != "paragraph" || !ok || strings.TrimSpace(recipient) == "" {
				return false
			}
		}
	}
	return true
}

func workshopPDFField(parts []CatalogDocumentBlock) CatalogDocumentBlock {
	field := CatalogDocumentBlock{BlockID: parts[0].BlockID, Type: "paragraph"}
	words := make([]string, 0, len(parts))
	for _, part := range parts {
		text := part.Text
		if textWithoutCheck, checked := strings.CutPrefix(text, "\uf0fc "); checked {
			text = "✓ " + textWithoutCheck
		} else if part.Type == "paragraph" {
			text = strings.ReplaceAll(text, "\u00ad", "")
		}
		words = append(words, text)
		for _, id := range part.EvidenceIDs {
			if !slices.Contains(field.EvidenceIDs, id) {
				field.EvidenceIDs = append(field.EvidenceIDs, id)
			}
		}
	}
	field.Text = strings.Join(words, " ")
	return field
}

func applyWorkshopPDFPanel(doc *CatalogDocument, source *string, raw []byte) {
	if len(raw) == 0 || doc == nil || source == nil || *source == "" || len(doc.Blocks) != len(doc.WorkshopLayout) {
		return
	}
	var panel workshopPDFPanel
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if !json.Valid(raw) || decoder.Decode(&panel) != nil || panel.Version != 1 || panel.SourceRevisionID != *source ||
		panel.RecipientCount < 2 || panel.RecipientCount > 12 || len(panel.HeadingBefore) != 2 {
		return
	}
	blocks, roles := doc.Blocks, doc.WorkshopLayout
	start := panel.PanelStart
	if start < 4 || start >= len(blocks)-10-panel.RecipientCount || roles[0] != "summary" ||
		!strings.HasPrefix(blocks[0].BlockID, "full-prose:introduction:") {
		return
	}
	end := start + 10 + panel.RecipientCount
	body := 1
	if roles[1] == "diagram" {
		body++
	}
	first, second := panel.HeadingBefore[0], panel.HeadingBefore[1]
	if first <= body || second <= first || second >= start || roles[first] != "reading" || roles[second] != "reading" ||
		roles[start-1] != "reading" || roles[end] != "reading" || !validWorkshopPDFFields(blocks[start:end]) {
		return
	}

	ids := make([]string, len(blocks))
	seen := make(map[string]bool, len(blocks))
	for i, block := range blocks {
		if block.BlockID == "" || strings.ContainsAny(block.BlockID, "\r\n") || seen[block.BlockID] || block.SourceOrder != i+1 {
			return
		}
		if i <= end && workshopRoles[roles[i]] != block.Type {
			return
		}
		if i >= body && i < end && roles[i] != "reading" && roles[i] != "section" && roles[i] != "notice" {
			return
		}
		ids[i] = block.BlockID
		seen[block.BlockID] = true
	}
	digest := sha256.Sum256([]byte(strings.Join(ids, "\n")))
	if hex.EncodeToString(digest[:]) != panel.BlockIDsSHA256 {
		return
	}

	// Keep both completed sentences at the page boundary. Joining the source
	// fragments again here would alter the published rewrite.
	reordered := make([]CatalogDocumentBlock, 0, len(blocks))
	layout := make([]string, 0, len(blocks))
	add := func(block CatalogDocumentBlock, role string) {
		block.SourceOrder = len(reordered) + 1
		reordered = append(reordered, block)
		layout = append(layout, role)
	}
	for i := range body {
		add(blocks[i], roles[i])
	}
	fields := blocks[start:end]
	for _, parts := range [][]CatalogDocumentBlock{fields[:2], fields[2:4], fields[4:6], fields[8:]} {
		add(workshopPDFField(parts), "reading")
	}
	for i := body; i < start; i++ {
		if i == first {
			add(fields[6], roles[start+6])
		}
		if i == second {
			add(fields[7], roles[start+7])
		}
		add(blocks[i], roles[i])
	}
	for i := end; i < len(blocks); i++ {
		add(blocks[i], roles[i])
	}
	doc.Blocks, doc.WorkshopLayout = reordered, layout
	doc.UniversalArticle = nil
}
