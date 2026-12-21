package main

import (
	"context"
	"mime"
	"net/http"
	"strconv"
	"strings"
	"time"
)

type catalogDiagram struct {
	Version int    `json:"version"`
	SHA256  string `json:"sha256"`
	Width   int    `json:"width"`
	Height  int    `json:"height"`
	Kind    string `json:"kind"`
}

func (d catalogDiagram) valid() bool {
	return d.Version == 1 && (d.Kind == "trace" || d.Kind == "geometry") &&
		d.Width >= 1 && d.Width <= 8192 && d.Height >= 1 && d.Height <= 8192 && d.Width*d.Height <= 16_000_000 &&
		paidCatalogDigestPattern.MatchString(d.SHA256)
}

type catalogDiagramStore interface {
	catalogDiagramForImage(context.Context, string) (catalogDiagram, bool)
}

// Use only metadata attached to the exact original object. Its source rights
// and the state of any retained derivative must still permit this projection.
func (s *postgresCatalogStore) catalogDiagramForImage(ctx context.Context, key string) (catalogDiagram, bool) {
	var diagram catalogDiagram
	err := s.pool.QueryRow(ctx, `
		SELECT artifact.metadata->'diagram_vector'
		FROM source_artifacts artifact
		JOIN source_snapshots original ON original.source_snapshot_id=artifact.source_snapshot_id
			AND original.object_key=artifact.object_key AND original.content_sha256=artifact.content_sha256
		LEFT JOIN source_snapshots derived
			ON derived.content_sha256=(artifact.metadata#>>'{diagram_vector,sha256}')::bpchar
		LEFT JOIN source_artifacts vector ON vector.source_snapshot_id=derived.source_snapshot_id
		WHERE artifact.content_sha256=$1 AND artifact.object_key=$2
			AND artifact.media_type IN ('image/png','image/jpeg','image/webp','image/gif')
			AND artifact.extraction_status<>'quarantined' AND original.takedown_status='active'
			AND jsonb_typeof(artifact.metadata->'diagram_vector')='object'
			AND (NOT (artifact.metadata ? 'raster_dimensions') OR
				artifact.metadata->'raster_dimensions' = jsonb_build_object(
					'width',artifact.metadata#>'{diagram_vector,width}', 'height',artifact.metadata#>'{diagram_vector,height}'))
			AND (derived.source_snapshot_id IS NULL OR derived.takedown_status='active')
			AND vector.extraction_status IS DISTINCT FROM 'quarantined'
			AND NOT EXISTS (
				SELECT 1 FROM source_review_items quarantine
				WHERE quarantine.item_kind='quarantine' AND quarantine.status<>'approved'
					AND (quarantine.source_snapshot_ids ? original.source_snapshot_id::text
						OR quarantine.source_snapshot_ids ? derived.source_snapshot_id::text)
			)`, catalogObjectDigest(key), key).Scan(&diagram)
	return diagram, err == nil
}

func acceptsCatalogDiagram(header http.Header) bool {
	for _, line := range header.Values("Accept") {
		for choice := range strings.SplitSeq(line, ",") {
			media, params, err := mime.ParseMediaType(choice)
			if err != nil || media != "image/svg+xml" {
				continue
			}
			if value, ok := params["q"]; ok {
				quality, err := strconv.ParseFloat(value, 64)
				return err == nil && quality > 0 && quality <= 1
			}
			return true
		}
	}
	return false
}

func (s *Server) readCatalogDiagram(ctx context.Context, original string, acceptGzip bool) cachedCatalogImage {
	store, ok := s.catalog.(catalogDiagramStore)
	if !ok {
		return cachedCatalogImage{}
	}
	// Leave time in the normal media deadline for the raster fallback.
	ctx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	diagram, ok := store.catalogDiagramForImage(ctx, original)
	if !ok || !diagram.valid() {
		return cachedCatalogImage{}
	}
	key := "sources/" + diagram.SHA256[:16] + "/" + diagram.SHA256
	entry, err := s.catalogImageCache.readForEncoding(ctx, s.catalogImageReader, key, diagram, acceptGzip)
	if err != nil || ctx.Err() != nil {
		return cachedCatalogImage{}
	}
	return entry
}
