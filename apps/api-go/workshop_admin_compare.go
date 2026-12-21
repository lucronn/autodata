package main

import (
	"context"
	"errors"
	"net/http"
	"time"

	"github.com/jackc/pgx/v5"
)

// Both the document and each figure request must still resolve to the
// article's active source. An earlier job or publication may use a different one.
const adminComparisonJoinSQL = `
    FROM canonical_articles a
    JOIN source_snapshots descriptor ON descriptor.source_snapshot_id=a.descriptor_source_snapshot_id
    ` + paidArticleCurrentJoinSQL + `
    JOIN canonical_article_source_revisions sr
        ON sr.canonical_article_id=a.canonical_article_id AND sr.source_revision_id=c.source_revision_id
`
const adminComparisonWhereSQL = `
    WHERE a.canonical_article_id=$1::uuid AND a.current_source_revision_id=sr.source_revision_id
      AND a.takedown_status='active' AND descriptor.takedown_status='active'
      AND c.availability='available' AND c.takedown_status='active'
      AND ` + lifecycleEligibleSQL + `
      AND ` + catalogSourceRevisionEligibleSQL + `
      AND ` + catalogSourceRevisionPublicationSQL + ` `

const adminComparisonFromSQL = adminComparisonJoinSQL + adminComparisonWhereSQL

// The current view falls back to the source when a rewrite is missing or
// rejected. Never present that fallback as a second, published document.
const adminComparisonStateSQL = `
    CASE WHEN c.processing_state='failed' AND ` + adminWaitingModelSQL + ` THEN 'waiting_model'
         ELSE coalesce(c.processing_state,'') END`

const adminComparisonSQL = `
    SELECT a.canonical_article_id::text, coalesce(a.title,''), a.provider_slug,
           coalesce(l.label,concat_ws(' ',v.model_year,v.make,v.model)),
           coalesce(a.vehicle_configuration_id::text,''), v.model_year, v.make, v.model, coalesce(v.region,''),
           sr.source_revision_id::text, sr.captured_at, sr.source_document, sr.source_images,
           ` + adminComparisonStateSQL + `, coalesce(c.processing_error_code,''),
           publication.published_at, CASE WHEN publication.published_at IS NOT NULL THEN c.document END,
           CASE WHEN j.checkpoint #>> '{workshop_quality,revision_id}'=publication.canonical_article_revision_id::text
                  OR (publication.published_at IS NULL AND j.status='needs_review'
                      AND j.error_code IN ('REWRITE_WORDING_BELOW_90','REWRITE_LAYOUT_BELOW_90','REWRITE_WORDING_UNSCORABLE'))
                THEN j.checkpoint->'workshop_quality' END
    ` + adminComparisonJoinSQL + `
    JOIN vehicles v ON v.vehicle_id=a.vehicle_id
    LEFT JOIN (` + adminLabelsSQL + `) l ON l.id=a.vehicle_configuration_id
    LEFT JOIN source_fetch_jobs j ON j.source_fetch_job_id=a.current_job_id
        AND j.canonical_article_id=a.canonical_article_id AND j.source_revision_id=sr.source_revision_id
    LEFT JOIN canonical_article_revisions publication
        ON publication.canonical_article_revision_id=c.canonical_revision_id
       AND publication.canonical_article_id=a.canonical_article_id
       AND publication.source_revision_id=sr.source_revision_id
       AND publication.status='published' AND c.content_origin='canonical'` + adminComparisonWhereSQL

type adminComparison struct {
	Quality     *workshopQuality `json:"quality,omitempty"`
	Title       string           `json:"title"`
	Provider    string           `json:"provider"`
	Vehicle     string           `json:"vehicle"`
	CapturedAt  time.Time        `json:"captured_at"`
	PublishedAt *time.Time       `json:"published_at,omitempty"`
	State       string           `json:"state,omitempty"`
	Error       string           `json:"error,omitempty"`
	Original    string           `json:"original"`
	Workshop    string           `json:"workshop,omitempty"`
}

func (s *Server) workshopAdminCompare(w http.ResponseWriter, r *http.Request) {
	query, ok := commerceQuery(r, "article")
	if !ok || !commerceUUID(query.Get("article")) {
		adminMessage(w, 400, "Choose a saved article.")
		return
	}
	store, ok := s.catalog.(*postgresCatalogStore)
	if !ok || store == nil || store.pool == nil {
		adminUnavailable(w)
		return
	}
	data, err := store.adminComparison(r.Context(), query.Get("article"))
	if errors.Is(err, pgx.ErrNoRows) {
		adminMessage(w, 404, "This article has no available source copy.")
		return
	}
	if err != nil {
		adminUnavailable(w)
		return
	}
	writeJSON(w, 200, data)
}

func (s *postgresCatalogStore) adminComparison(ctx context.Context, id string) (adminComparison, error) {
	var data adminComparison
	var vehicle CatalogConfiguration
	var source string
	var original, published, quality []byte
	var images []CatalogImage
	err := s.pool.QueryRow(ctx, adminComparisonSQL, id).Scan(
		&id, &data.Title, &data.Provider, &data.Vehicle,
		&vehicle.ID, &vehicle.Year, &vehicle.Make, &vehicle.Model, &vehicle.Region,
		&source, &data.CapturedAt, &original, &images,
		&data.State, &data.Error, &data.PublishedAt, &published, &quality)
	if err != nil {
		return adminComparison{}, err
	}
	for i := range images {
		images[i].URL = ""
		if validAdminFigure(images[i]) {
			images[i].URL = adminFigureURL(id, source, i)
		}
	}
	doc := projectCatalogDocument(original, catalogArticleLinkProjection{})
	if doc == nil || len(doc.Blocks) == 0 {
		return adminComparison{}, ErrCatalogInvalid
	}
	data.Original = renderCatalogBlocks(doc, images, true)
	if data.PublishedAt != nil {
		var tools map[string]*socketBlock
		if vehicle.ID != "" && vagueSocket.Match(published) {
			tools = s.catalogSocketEdits(ctx, vehicle.ID, source)
		}
		doc = projectCatalogReaderDocument(published, catalogArticleLinkProjection{}, tools)
		if doc == nil || len(doc.Blocks) == 0 {
			return adminComparison{}, ErrCatalogInvalid
		}
		labelWheelHubTool(vehicle, doc)
		data.Quality = readWorkshopQuality(quality, doc)
		data.Workshop = renderCatalogBlocks(doc, images, true)
	} else {
		data.Quality = readWorkshopQuality(quality, nil)
	}
	return data, nil
}
