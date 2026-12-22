package main

import (
	"encoding/json"
	"regexp"
	"slices"
	"strings"
)

// This is a separate binding from workshop_quality: a historical score can
// predate the structured article, and neither one can authorize the other.
const workshopUniversalArticleSQL = `CASE WHEN $5 AND reader_job.job_kind='article'
    AND reader_job.request_generation=a.request_generation
    AND view_row.availability='available' AND view_row.takedown_status='active'
    AND view_row.canonical_revision_id=a.current_canonical_revision_id
    AND view_row.source_revision_id=a.current_source_revision_id
    AND reader_job.checkpoint #>> '{universal_article,revision_id}'=view_row.canonical_revision_id::text
    THEN reader_job.checkpoint #> '{universal_article,article}' END`

// The public document allows only v1.0 service fields. A new or incomplete
// checkpoint must leave the existing ordered reader available.
type universalField func(any) bool
type universalFields map[string]universalField

func universalObject(fields universalFields) universalField {
	return func(value any) bool {
		object, ok := value.(map[string]any)
		if !ok || len(object) != len(fields) {
			return false
		}
		for key, entry := range object {
			if check := fields[key]; check == nil || !check(entry) {
				return false
			}
		}
		return true
	}
}

func universalList(item universalField) universalField {
	return func(value any) bool {
		entries, ok := value.([]any)
		if !ok {
			return false
		}
		for _, entry := range entries {
			if !item(entry) {
				return false
			}
		}
		return true
	}
}

func universalEnum(allowed ...string) universalField {
	return func(value any) bool {
		s, ok := value.(string)
		return ok && slices.Contains(allowed, s)
	}
}

func universalOptional(check universalField) universalField {
	return func(value any) bool { return value == nil || check(value) }
}

var universalResource = regexp.MustCompile(`(?i)(?:https?|ftp|s3)://|(?:^|\s)/(?:api|v1)/|javascript:|data:(?:text/html|image/)`)

func universalText(value any) bool {
	text, ok := value.(string)
	return ok && strings.TrimSpace(text) != "" && !universalResource.MatchString(text)
}

func universalStepNumber(value any) bool {
	n, ok := catalogJSONListNumber(value)
	return ok && n > 0
}

var (
	optionalServiceText = universalOptional(universalText)
	serviceTextList     = universalList(universalText)
	universalArticleV1  = universalObject(universalFields{
		"schema_version": universalEnum("1.0"),
		"doc_type":       universalEnum("procedure", "diagnostic", "tsb", "specification", "maintenance", "theory"),
		"title":          universalText, "summary": optionalServiceText,
		"applicability": universalObject(universalFields{
			"years": optionalServiceText, "makes_models": serviceTextList, "engines": serviceTextList,
			"transmissions": serviceTextList, "drivetrains": serviceTextList, "vin_ranges": serviceTextList,
			"exclusions": optionalServiceText,
		}),
		"identifiers": universalObject(universalFields{
			"dtcs": serviceTextList, "bulletin_number": optionalServiceText, "system_category": optionalServiceText,
			"subsystems": serviceTextList,
		}),
		"safety_and_alerts": universalList(universalObject(universalFields{
			"severity": universalEnum("danger", "warning", "caution", "note"),
			"scope":    universalEnum("global", "removal", "installation", "testing"), "text": universalText,
		})),
		"prerequisites": serviceTextList,
		"tools_and_materials": universalObject(universalFields{
			"special_tools": universalList(universalObject(universalFields{
				"tool_id": optionalServiceText, "name": optionalServiceText, "purpose": optionalServiceText,
			})),
			"standard_tools": serviceTextList, "consumables": serviceTextList, "one_time_use_parts": serviceTextList,
		}),
		"specifications": universalObject(universalFields{
			"torque": universalList(universalObject(universalFields{
				"fastener": optionalServiceText, "value": universalText, "sequence_or_angle": optionalServiceText, "notes": optionalServiceText,
			})),
			"electrical_and_testing": universalList(universalObject(universalFields{
				"parameter": optionalServiceText, "expected_value": universalText, "conditions": optionalServiceText,
			})),
			"mechanical_and_fluids": universalList(universalObject(universalFields{
				"parameter": optionalServiceText, "value": universalText, "conditions": optionalServiceText,
			})),
		}),
		"tsb_context": universalObject(universalFields{
			"customer_concern": optionalServiceText, "root_cause": optionalServiceText,
			"affected_parts": universalList(universalObject(universalFields{
				"old_part_number": optionalServiceText, "new_part_number": optionalServiceText, "description": optionalServiceText,
			})),
		}),
		"system_theory": universalList(universalObject(universalFields{
			"topic": optionalServiceText, "points": serviceTextList,
		})),
		"diagnostic_workflows": universalList(universalObject(universalFields{
			"heading": optionalServiceText, "setup": optionalServiceText, "decision_notes": serviceTextList,
			"steps": universalList(universalObject(universalFields{
				"step": universalStepNumber, "action": universalText, "expected_normal": optionalServiceText,
				"if_abnormal": optionalServiceText, "media_ref": optionalServiceText,
			})),
		})),
		"pinouts_and_circuits": universalList(universalObject(universalFields{
			"connector_name": optionalServiceText,
			"pins": universalList(universalObject(universalFields{
				"pin": optionalServiceText, "wire_color": optionalServiceText,
				"circuit": optionalServiceText, "expected_reading": optionalServiceText,
			})),
		})),
		"service_procedures": universalList(universalObject(universalFields{
			"phase":   universalOptional(universalEnum("removal", "disassembly", "inspection", "installation", "adjustment", "bleeding")),
			"heading": optionalServiceText,
			"steps": universalList(universalObject(universalFields{
				"step": universalStepNumber, "action": universalText, "inline_specs": serviceTextList,
				"tool_refs": serviceTextList, "caution": optionalServiceText, "media_ref": optionalServiceText,
			})),
		})),
		"post_service_verification": serviceTextList,
		"media": universalList(universalObject(universalFields{
			"ref_id": universalText, "caption": optionalServiceText,
			"media_type": universalOptional(universalEnum("scope_capture", "schematic", "exploded_view", "location_photo", "table")),
			"callouts": universalList(universalObject(universalFields{
				"label": optionalServiceText, "description": optionalServiceText,
			})),
		})),
	})
)

func (doc *CatalogDocument) applyUniversalArticle(raw json.RawMessage) {
	if doc == nil {
		return
	}
	doc.UniversalArticle = nil
	if len(doc.Blocks) == 0 || len(raw) == 0 {
		return
	}
	var article map[string]any
	if json.Unmarshal(raw, &article) != nil || !universalArticleV1(article) {
		return
	}

	// This projection cannot introduce assets or change media authorization.
	// Each ref names one image block whose asset the normal reader resolves.
	images := make(map[string]bool)
	for _, block := range doc.Blocks {
		if block.Type == "image" {
			if _, exists := images[block.BlockID]; exists || block.BlockID == "" || block.Status == "unavailable" {
				return
			}
			images[block.BlockID] = false
		}
	}
	media := article["media"].([]any)
	if len(media) != len(images) {
		return
	}
	for _, entry := range media {
		id := entry.(map[string]any)["ref_id"].(string)
		if seen, exists := images[id]; !exists || seen {
			return
		}
		images[id] = true
	}
	for _, key := range []string{"service_procedures", "diagnostic_workflows"} {
		for _, group := range article[key].([]any) {
			for _, step := range group.(map[string]any)["steps"].([]any) {
				if ref, ok := step.(map[string]any)["media_ref"].(string); ok && !images[ref] {
					return
				}
			}
		}
	}
	doc.UniversalArticle = raw
}
