package main

import (
	"context"
	"regexp"
	"strings"
)

type socketEdit struct {
	BlockID         string `json:"block_id"`
	ItemIndex       int    `json:"item_index"`
	Phrase          string `json:"phrase"`
	size            string
	factoryWheelNut bool
}

type socketBlock struct {
	node  map[string]any
	edits []socketEdit
}

var vagueSocket = regexp.MustCompile(`(?i)\b(?:proper(?:ly)?|correct(?:ly)?|appropriate(?:ly)?|suitabl[ey]|right|specified|required)(?:[\s-]+sized?)?\s+socket\b`)
var vowelSoundSize = regexp.MustCompile(`^(?:8[0-9]?|11|18)\b`)
var socketSize = regexp.MustCompile(`^(?:[1-9][0-9]?(?:\.5)? mm|(?:(?:1 )?[1-9][0-9]?/(?:2|4|8|16|32)|[12]) in)$`)

// Resolve against active material at read time. A later capture or withdrawal
// must immediately affect the match, including a newly conflicting size.
func (s *postgresCatalogStore) catalogSocketEdits(ctx context.Context, configuration, source string) map[string]*socketBlock {
	ctx, cancel := context.WithTimeout(ctx, catalogStatusReadTimeout)
	defer cancel()
	rows, err := s.pool.Query(ctx, `
		WITH eligible AS (
			SELECT e.*
			FROM workshop_tool_evidence e
			JOIN canonical_articles a ON a.canonical_article_id=e.canonical_article_id
				AND a.current_source_revision_id=e.source_revision_id
			JOIN source_snapshots descriptor ON descriptor.source_snapshot_id=a.descriptor_source_snapshot_id
			JOIN canonical_article_source_revisions sr ON sr.source_revision_id=e.source_revision_id
			`+paidArticleCurrentJoinSQL+`
			WHERE e.component IN (
				SELECT component FROM workshop_tool_evidence
				WHERE source_revision_id=$2::uuid AND edit_slots<>'[]'::jsonb
			) AND `+paidArticleScopeSQL+` AND `+lifecycleEligibleSQL+` AND `+lifecycleListedArticleSQL+`
			AND `+catalogSourceRevisionEligibleSQL+` AND descriptor.takedown_status='active'
			AND c.source_revision_id=e.source_revision_id AND c.availability='available' AND c.takedown_status='active'
			AND NOT EXISTS (SELECT 1 FROM source_artifacts artifact
				WHERE artifact.source_snapshot_id=sr.body_source_snapshot_id AND artifact.extraction_status='quarantined')
		)
		SELECT target.edit_slots, min(size),
			target.component='wheel nut' AND bool_or(cardinality(peer.reviewed_sources)>0)
		FROM eligible target JOIN eligible peer USING(component)
		CROSS JOIN LATERAL unnest(peer.socket_sizes) size
		WHERE target.source_revision_id=$2::uuid AND target.edit_slots<>'[]'::jsonb
		GROUP BY target.component, target.edit_slots
		HAVING count(DISTINCT size)=1`, configuration, source)
	if err != nil {
		return nil
	}
	defer rows.Close()
	blocks := make(map[string]*socketBlock)
	for rows.Next() {
		var edits []socketEdit
		var size string
		var factory bool
		if rows.Scan(&edits, &size, &factory) != nil || !socketSize.MatchString(size) {
			return nil
		}
		for _, edit := range edits {
			if edit.BlockID == "" || !vagueSocket.MatchString(edit.Phrase) {
				continue
			}
			edit.size, edit.factoryWheelNut = size, factory
			if blocks[edit.BlockID] == nil {
				blocks[edit.BlockID] = &socketBlock{}
			}
			block := blocks[edit.BlockID]
			block.edits = append(block.edits, edit)
		}
	}
	if rows.Err() != nil {
		return nil
	}
	return blocks
}

func (b *socketBlock) apply() {
	for _, edit := range b.edits {
		switch b.node["type"] {
		case "paragraph", "step":
			if edit.ItemIndex == -1 {
				edit.applyText(b.node)
			}
		case "ordered_list", "unordered_list":
			items, _ := b.node["items"].([]any)
			if edit.ItemIndex < 0 || edit.ItemIndex >= len(items) {
				continue
			}
			switch item := items[edit.ItemIndex].(type) {
			case string:
				items[edit.ItemIndex] = edit.replace(item)
			case map[string]any:
				edit.applyText(item)
			}
		}
	}
}

func (e socketEdit) applyText(node map[string]any) {
	if text, ok := node["text"].(string); ok && node["article_links"] == nil && node["target_article_id"] == nil {
		node["text"] = e.replace(text)
	}
}

func (e socketEdit) replace(text string) string {
	if strings.Count(strings.ToLower(text), "socket") != 1 {
		return text
	}
	before, after, found := strings.Cut(text, e.Phrase)
	if !found {
		return text
	}
	article := "a "
	if vowelSoundSize.MatchString(e.size) {
		article = "an "
	}
	tool := article + e.size + " socket"
	if e.factoryWheelNut {
		if rest, ok := strings.CutPrefix(after, " and the torque wrench, tighten "); before == "Using " && ok {
			return "Use " + tool + " for standard factory wheel nuts. With a torque wrench, tighten " +
				rest
		}
		tool += " (standard factory wheel nuts only)"
	}
	if before == "" {
		tool = "A" + tool[1:]
	}
	return before + tool + after
}

// GM's 2015 US Terrain service manual, Tires and Wheels, Removal Procedure
// figure 1 and Special Tools chart (2.4 L and 3.6 L), identifies J-42450-A.
// Bind the reviewed tool to the illustration and stud-face cleaning step.
// The adjacent rotor face and stud threads are separate operations.
var studFaceCleaning = regexp.MustCompile(`(?i)^(?:using the (?:appropriate )?special tool \(1\), clean (?:the surface )?around the wheel studs|clean (?:the surface )?around the wheel studs with the (?:appropriate )?special tool \(1\))\.$`)

func labelWheelHubTool(vehicle CatalogConfiguration, document *CatalogDocument) {
	if document == nil || vehicle.Year != 2015 || vehicle.Region != "US" ||
		!strings.EqualFold(vehicle.Make, "GMC") || !strings.EqualFold(vehicle.Model, "Terrain") {
		return
	}
	for i, block := range document.Blocks {
		if i == 0 || block.Type != "ordered_list" || len(block.Items) == 0 {
			continue
		}
		figure := document.Blocks[i-1]
		if figure.Type != "image" || !strings.EqualFold(figure.Alt, "Tools for Brake Rotor") || figure.Status != "available" {
			continue
		}
		if text, ok := block.Items[0].(string); ok && studFaceCleaning.MatchString(text) {
			document.UniversalArticle = nil
			block.Items[0] = "Use the J-42450-A wheel hub resurfacing kit (1) to clean the mounting surface around each wheel stud."
		}
	}
}
