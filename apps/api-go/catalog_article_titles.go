package main

import (
	"context"
	"encoding/json"
	"regexp"
	"strings"
)

// An explicit instruction may name a listed procedure without a provider
// link. Only consider complete titles, never a prefix of ordinary prose.
// A period between digits belongs to the title, as in an engine size of 2.0L.
var catalogTitleCue = regexp.MustCompile(`(?i)\b(?:refer to|see(?: also)?|consult|as described in)\s+(?:the\s+)?((?:[0-9]\.[0-9]|[^.!?\r\n]){3,384})(?:[.!?](?:\s|$)|$)`)

type catalogTitleResolver func([]string) (map[string]string, []byte)

type catalogTitleMention struct {
	blockID, kind, label string
	row, index           int
	block                map[string]any
}

// Keep the exact list item or table cell. A raw string becomes an inline
// text object only if its destination is confirmed.
func (m catalogTitleMention) placement(block map[string]any) (map[string]any, []any) {
	if block["type"] != m.kind {
		return nil, nil
	}
	if m.index < 0 {
		return block, nil
	}
	items, _ := block["items"].([]any)
	if m.kind == "table" {
		items, _ = block["columns"].([]any)
		if m.row >= 0 {
			rows, _ := block["rows"].([]any)
			if m.row >= len(rows) {
				return nil, nil
			}
			items = catalogTitleCells(rows[m.row])
		}
	}
	if m.index >= len(items) {
		return nil, nil
	}
	if text, ok := items[m.index].(string); ok {
		return map[string]any{"text": text}, items
	}
	node, _ := items[m.index].(map[string]any)
	return node, nil
}

func catalogTitleCells(value any) []any {
	if row, ok := value.(map[string]any); ok {
		value = row["cells"]
	}
	cells, _ := value.([]any)
	return cells
}

func (links catalogArticleLinkProjection) collectTitleMentions(result []catalogTitleMention, raw, out map[string]any) []catalogTitleMention {
	id, _ := raw["block_id"].(string)
	kind, _ := raw["type"].(string)
	if len(result) > maxCatalogArticleLinkTargets || len(id) > 256 || raw["href"] != nil || raw["target_ref_sha256"] != nil ||
		raw["target_article_id"] != nil || links.retained[id].targetSHA256 != "" {
		return result
	}
	add := func(value any, row, index int) {
		for _, binding := range links.inline[id] {
			if binding.itemIndex != index {
				continue
			}
			if kind == "table" && binding.cellSHA256 != "" && binding.tableRow == row {
				return
			}
			if kind != "table" && binding.cellSHA256 == "" {
				return
			}
		}
		if item, ok := value.(map[string]any); ok {
			value = item["text"]
		}
		text, _ := value.(string)
		record := func(label string) {
			label = strings.TrimSpace(label)
			if len(result) > maxCatalogArticleLinkTargets || len(label) > 384 || len(strings.Fields(label)) < 2 {
				return
			}
			result = append(result, catalogTitleMention{
				blockID: id, kind: kind, label: label, row: row, index: index, block: out,
			})
		}
		if kind == "link" {
			record(text)
			return
		}
		for _, match := range catalogTitleCue.FindAllStringSubmatch(text, maxCatalogArticleLinkTargets+1) {
			record(match[1])
		}
	}
	switch kind {
	case "paragraph", "step", "callout", "link":
		add(raw, -1, -1)
	case "ordered_list", "unordered_list":
		items, _ := raw["items"].([]any)
		for i, item := range items {
			add(item, -1, i)
		}
	case "table":
		columns, _ := raw["columns"].([]any)
		for i, column := range columns {
			add(column, -1, i)
		}
		rows, _ := raw["rows"].([]any)
		for r, row := range rows {
			for i, cell := range catalogTitleCells(row) {
				add(cell, r, i)
			}
		}
	}
	return result
}

func indexCatalogSourceBlocks(value any, blocks map[string]map[string]any) {
	switch node := value.(type) {
	case []any:
		for _, child := range node {
			indexCatalogSourceBlocks(child, blocks)
		}
	case map[string]any:
		if id, ok := node["block_id"].(string); ok {
			if _, duplicate := blocks[id]; duplicate {
				blocks[id] = nil
			} else {
				blocks[id] = node
			}
		}
		for _, key := range []string{"blocks", "rows", "columns", "cells", "items"} {
			indexCatalogSourceBlocks(node[key], blocks)
		}
	}
}

func applyCatalogTitleMentions(mentions []catalogTitleMention, resolve catalogTitleResolver) {
	if len(mentions) == 0 {
		return
	}
	labels := make([]string, len(mentions))
	for i, mention := range mentions {
		labels[i] = strings.ToLower(mention.label)
	}
	targets, raw := resolve(labels)
	var source any
	if len(targets) == 0 || json.Unmarshal(raw, &source) != nil {
		return
	}
	blocks := make(map[string]map[string]any)
	indexCatalogSourceBlocks(source, blocks)
	for i, mention := range mentions {
		id := targets[labels[i]]
		if !commerceUUID(id) {
			continue
		}
		original, _ := mention.placement(blocks[mention.blockID])
		text, _ := original["text"].(string)
		if original["target_ref_sha256"] != nil || original["href"] != nil ||
			!hasInlineCatalogLabel(strings.ToLower(text), labels[i]) {
			continue
		}
		node, items := mention.placement(mention.block)
		if mention.kind == "link" {
			if strings.EqualFold(strings.TrimSpace(text), mention.label) {
				node["target_article_id"] = id
			}
		} else if appendInlineCatalogLink(node, mention.label, id) && items != nil {
			items[mention.index] = node
		}
	}
}

// Resolve all names in one bounded read. Require a unique listed descriptor
// within the same provider, configuration and supplier vehicle as the reader.
// Paid readers can prepare a new procedure. Demo readers need a stored one.
func (s *postgresCatalogStore) catalogTitleResolver(ctx context.Context, identity PaidArticleIdentity, source string, readyOnly bool) catalogTitleResolver {
	return func(titles []string) (map[string]string, []byte) {
		ctx, cancel := context.WithTimeout(ctx, catalogStatusReadTimeout)
		defer cancel()
		var targets map[string]string
		var original []byte
		err := s.pool.QueryRow(ctx, `
			WITH matches AS (
				SELECT lower(trim(a.title)) title, min(a.canonical_article_id::text) id
				FROM canonical_articles origin
				JOIN canonical_articles a ON a.provider_slug=origin.provider_slug
					AND a.scope_key=origin.scope_key AND a.vehicle_configuration_id=origin.vehicle_configuration_id
					AND a.vehicle_id=origin.vehicle_id AND a.source_vehicle_ref=origin.source_vehicle_ref
				JOIN source_snapshots descriptor ON descriptor.source_snapshot_id=a.descriptor_source_snapshot_id
				`+paidArticleCurrentJoinSQL+`
				WHERE origin.canonical_article_id=$1::uuid AND origin.vehicle_configuration_id=$2::uuid
					AND origin.source_vehicle_ref=$3 AND origin.provider_slug=$4
					AND origin.current_source_revision_id=$5::uuid
					AND EXISTS (SELECT 1 FROM source_snapshots proof
						WHERE proof.source_snapshot_id=origin.descriptor_source_snapshot_id AND proof.takedown_status='active')
					AND origin.membership_status='active' AND origin.takedown_status='active'
					AND lower(trim(a.title))=ANY($6::text[]) AND `+lifecycleListedArticleSQL+`
					AND `+lifecycleEligibleSQL+`
				GROUP BY lower(trim(a.title))
				HAVING count(*)=1 AND bool_and(a.canonical_article_id<>origin.canonical_article_id
					AND descriptor.takedown_status='active' AND c.takedown_status='active'
					AND (c.availability='available' OR NOT $7 AND (c.processing_state IS NULL
						OR c.processing_state NOT IN ('failed','needs_review') OR c.retryable)))
			)
			SELECT jsonb_object_agg(title,id), (SELECT source_document FROM canonical_article_source_revisions
				WHERE source_revision_id=$5::uuid AND canonical_article_id=$1::uuid)
			FROM matches HAVING count(*)>0`, identity.CanonicalArticleID, identity.ConfigurationID,
			identity.SourceVehicleRef, identity.ProviderSlug, source, titles, readyOnly).Scan(&targets, &original)
		if err != nil {
			return nil, nil
		}
		return targets, original
	}
}
