package main

import (
	"encoding/json"
	"regexp"
	"strings"
	"unicode/utf8"
)

type CatalogFigureLayout struct {
	Width  float64              `json:"width"`
	Height float64              `json:"height"`
	Labels []CatalogFigureLabel `json:"labels"`
}

type CatalogFigureLabel struct {
	Left     float64  `json:"left"`
	Top      float64  `json:"top"`
	FontSize float64  `json:"font_size"`
	Lines    []string `json:"lines"`
}

type CatalogRasterDimensions struct {
	Width  int `json:"width"`
	Height int `json:"height"`
}

func parseCatalogRasterDimensions(value any) *CatalogRasterDimensions {
	dimensions, ok := value.(map[string]any)
	if !ok || len(dimensions) != 2 {
		return nil
	}
	width, widthOK := dimensions["width"].(float64)
	height, heightOK := dimensions["height"].(float64)
	if !widthOK || !heightOK || width < 1 || width > 10000 || height < 1 || height > 10000 ||
		width != float64(int(width)) || height != float64(int(height)) {
		return nil
	}
	return &CatalogRasterDimensions{Width: int(width), Height: int(height)}
}

// Project the numeric placement and authored lines without passing through CSS
// or permitting malformed placement data to make the rest of a source unreadable.
func parseCatalogFigureLayout(value any) *CatalogFigureLayout {
	layout, ok := value.(map[string]any)
	if !ok || len(layout) != 3 {
		return nil
	}
	number := func(value any, low, high float64) (float64, bool) {
		v, ok := value.(float64)
		return v, ok && low <= v && v <= high
	}
	width, widthOK := number(layout["width"], 1, 10000)
	height, heightOK := number(layout["height"], 1, 10000)
	items, ok := layout["labels"].([]any)
	if !widthOK || !heightOK || !ok || len(items) < 1 || len(items) > 32 {
		return nil
	}
	result := &CatalogFigureLayout{Width: width, Height: height, Labels: make([]CatalogFigureLabel, 0, len(items))}
	for _, item := range items {
		label, ok := item.(map[string]any)
		if !ok || len(label) != 4 {
			return nil
		}
		left, leftOK := number(label["left"], 0, width)
		top, topOK := number(label["top"], 0, height)
		font, fontOK := number(label["font_size"], 5, 72)
		lines, ok := label["lines"].([]any)
		if !leftOK || !topOK || !fontOK || !ok || len(lines) < 1 || len(lines) > 8 {
			return nil
		}
		placement := CatalogFigureLabel{Left: left, Top: top, FontSize: font, Lines: make([]string, 0, len(lines))}
		for _, line := range lines {
			text, ok := line.(string)
			if !ok || text == "" || utf8.RuneCountInString(text) > 160 || strings.Join(strings.Fields(text), " ") != text {
				return nil
			}
			placement.Lines = append(placement.Lines, text)
		}
		result.Labels = append(result.Labels, placement)
	}
	return result
}

// The current view already checks the body and its retained resources for
// withdrawal. Only expand source images for bodies with verified labels.
const workshopFigureLabelsSQL = `(
	SELECT (
		SELECT jsonb_agg(jsonb_build_object(
			'image_id',image->'image_id','asset_id',image->'asset_id','id',image->'id',
			'storage_key',asset.object_key,'caption',body.metadata->'workshop_figure_labels'->asset.content_sha256::text))
		FROM jsonb_array_elements(sr.source_images) image
		JOIN source_artifacts asset ON asset.content_sha256=(image->>'content_sha256')::bpchar
			AND asset.object_key=image->>'storage_key' AND asset.extraction_status<>'quarantined'
		JOIN source_snapshots snap ON snap.source_snapshot_id=asset.source_snapshot_id
			AND snap.content_sha256=asset.content_sha256 AND snap.object_key=asset.object_key AND snap.takedown_status='active'
		WHERE image->>'status' IN ('available','localized')
			AND right(asset.object_key,64)=asset.content_sha256::text
			AND body.metadata->'workshop_figure_labels' ? asset.content_sha256::text
	)
	FROM source_artifacts body
	JOIN canonical_article_source_revisions sr ON sr.body_source_snapshot_id=body.source_snapshot_id
	WHERE sr.source_revision_id=view_row.source_revision_id AND sr.canonical_article_id=a.canonical_article_id
		AND body.source_snapshot_id=view_row.source_snapshot_id AND body.content_sha256=view_row.source_content_sha256
		AND body.extraction_status<>'quarantined' AND jsonb_typeof(body.metadata->'workshop_figure_labels')='object'
)`

var workshopFigureLabel = regexp.MustCompile(`^([0-9]{1,5}[A-Za-z]?|[A-Z]{2}[0-9]{2}[A-Z]{3}[0-9]{9})$`)

func applyWorkshopFigureLabels(images []CatalogImage, raw []byte) {
	var bindings []CatalogImage
	if len(raw) == 0 || json.Unmarshal(raw, &bindings) != nil {
		return
	}
	labels := make(map[paidCatalogAssetKey]string)
	counts := make(map[string]int)
	for _, binding := range bindings {
		key := paidCatalogAssetKey{paidCatalogImageAssetID(binding), binding.StorageKey}
		if !paidCatalogAssetPattern.MatchString(key.assetID) || !localCatalogImageKeyPattern.MatchString(key.objectKey) ||
			!workshopFigureLabel.MatchString(binding.Caption) {
			continue
		}
		counts[strings.ToUpper(binding.Caption)]++
		if _, duplicate := labels[key]; duplicate {
			labels[key] = ""
		} else {
			labels[key] = binding.Caption
		}
	}
	for i := range images {
		image := &images[i]
		label := labels[paidCatalogAssetKey{paidCatalogImageAssetID(*image), image.StorageKey}]
		if image.Caption == "" && image.Status != "unavailable" && counts[strings.ToUpper(label)] == 1 {
			image.Caption = "Fig. " + label
		}
	}
}
