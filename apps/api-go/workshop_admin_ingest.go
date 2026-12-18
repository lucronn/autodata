package main

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
)

// Use the selector's exact, resolved configuration for both actions. A vehicle
// can own multiple trims, so a base vehicle ID must never pick a default here.
const adminIngestConfigurationSQL = `
	SELECT vc.vehicle_configuration_id AS id, vc.vehicle_id
	FROM vehicle_configurations vc
	JOIN vehicle_identity_bases vib USING (vehicle_identity_base_id)
	CROSS JOIN LATERAL (SELECT ` + catalogConfigurationFields + `)
		flags(id,vehicle_id,year,make,model,region,trim,engine,variant,unverified,body,drive,complete,unresolved)
	WHERE vib.vehicle_id=vc.vehicle_id AND vib.region='US' AND flags.complete AND NOT flags.unverified AND NOT flags.unresolved
		AND ` + catalogModelIdentityFilter

// Match the continuous new-article worker's first-run admission rules. An
// older descriptor can be prepared, but the worker cannot resume old jobs.
const adminPrepareArticleSQL = `
	a.current_job_id IS NULL AND a.current_source_revision_id IS NULL AND a.current_canonical_revision_id IS NULL
	AND a.request_generation=0 AND a.takedown_status='active'
	AND a.target_normalization_version='ordered-article-v1' AND a.target_rewrite_profile_version='full-prose-auto-v1'
	AND NOT EXISTS (SELECT 1 FROM source_fetch_jobs previous
		WHERE previous.job_kind='article' AND previous.canonical_article_id=a.canonical_article_id)
	AND NOT EXISTS (SELECT 1 FROM canonical_article_source_revisions previous
		WHERE previous.canonical_article_id=a.canonical_article_id)
	AND EXISTS (SELECT 1 FROM source_snapshots descriptor
		WHERE descriptor.source_snapshot_id=a.descriptor_source_snapshot_id AND descriptor.takedown_status='active')
	AND ` + lifecycleListedArticleSQL + ` AND ` + lifecycleEligibleSQL

const adminIndexReadySQL = `
	count(sc.current_job_id)<2 AND count(*) FILTER (
		WHERE sc.status IN ('failed','partial','needs_review','not_configured')
			OR j.status IN ('failed','needs_review','dead_letter')
	)=0`

type workshopAdminIngestStore interface {
	adminIngestTarget(ctx context.Context, configurationID, articleID string) (vehicleID string, ready bool, err error)
}

func (s *postgresCatalogStore) adminIngestTarget(ctx context.Context, configurationID, articleID string) (string, bool, error) {
	if s == nil || s.pool == nil {
		return "", false, errors.New("catalog unavailable")
	}
	var row pgx.Row
	if articleID != "" {
		row = s.pool.QueryRow(ctx, `
			SELECT cfg.vehicle_id::text, `+adminPrepareArticleSQL+`
			FROM (`+adminIngestConfigurationSQL+`) cfg
			JOIN canonical_articles a ON a.vehicle_configuration_id=cfg.id
			WHERE cfg.id=$1::uuid AND a.canonical_article_id=$2::uuid`, configurationID, articleID)
	} else {
		// The worker ensures one job per provider under a vehicle lock. It
		// shares existing work, even terminal jobs, so only start missing work.
		row = s.pool.QueryRow(ctx, `
			SELECT cfg.vehicle_id::text, `+adminIndexReadySQL+`
			FROM (`+adminIngestConfigurationSQL+`) cfg
			LEFT JOIN catalog_article_provider_scopes sc ON sc.scope_key='configuration:'||cfg.id::text
			LEFT JOIN source_fetch_jobs j ON j.source_fetch_job_id=sc.current_job_id
			WHERE cfg.id=$1::uuid GROUP BY cfg.vehicle_id`, configurationID)
	}
	var vehicleID string
	var ready bool
	err := row.Scan(&vehicleID, &ready)
	return vehicleID, ready, err
}

func (s *Server) workshopAdminIngest(w http.ResponseWriter, r *http.Request, actor, action, vehicleID, articleID string) {
	if strings.TrimSpace(actor) == "" {
		adminMessage(w, http.StatusForbidden, "Sign in as an administrator to start ingestion.")
		return
	}
	validAction := action == "index" && articleID == "" || action == "prepare" && commerceUUID(articleID)
	if !validAction || !commerceUUID(vehicleID) {
		adminMessage(w, http.StatusBadRequest, "Choose a valid vehicle and action.")
		return
	}
	status, message := s.scheduleWorkshopIngest(r, vehicleID, articleID)
	slog.Info("workshop admin ingestion", "actor", actor, "action", action,
		"configuration_id", vehicleID, "article_id", articleID, "status", status)
	adminMessage(w, status, message)
}

const (
	adminIngestUnconfirmed = "Could not confirm scheduling. Refresh the job list to check."
	adminIngestBlocked     = "This item needs review before it can be processed."
)

func (s *Server) scheduleWorkshopIngest(r *http.Request, configurationID, articleID string) (int, string) {
	store, ok := s.catalog.(workshopAdminIngestStore)
	if !ok || s.ingestionClient == nil {
		return http.StatusServiceUnavailable, "Ingestion is temporarily unavailable."
	}
	ctx, cancel := context.WithTimeout(r.Context(), 4*time.Second)
	defer cancel()
	vehicleID, ready, err := store.adminIngestTarget(ctx, configurationID, articleID)
	if errors.Is(err, pgx.ErrNoRows) {
		return http.StatusNotFound, "This vehicle or article is unavailable for ingestion."
	}
	if err != nil || !commerceUUID(vehicleID) {
		return http.StatusServiceUnavailable, "Could not verify the selected vehicle."
	}
	if !ready {
		return http.StatusConflict, "This item already has a job or needs review."
	}

	payload := map[string]any{"scope": "articles", "vehicle_id": vehicleID, "vehicle_configuration_id": configurationID}
	if articleID != "" {
		payload["scope"] = "article"
		payload["canonical_article_id"] = articleID
	}
	key, body, err := catalogHydrationRequest(payload)
	if err != nil {
		return http.StatusInternalServerError, "Could not create the ingestion request."
	}
	request := r.Clone(ctx)
	request.Header.Del("X-Autodata-Owner-Id")
	request.Header.Del("X-Autodata-Organization-Id")
	status, raw, err := s.ingestionClient.Do(request, "/v1/catalog/ensure", body, key)
	if err != nil {
		return http.StatusBadGateway, adminIngestUnconfirmed
	}
	if status == http.StatusConflict {
		return http.StatusConflict, adminIngestBlocked
	}
	if status != http.StatusAccepted && status != http.StatusOK {
		return http.StatusBadGateway, adminIngestUnconfirmed
	}
	return workshopIngestAcknowledgement(raw, articleID)
}

func workshopIngestAcknowledgement(raw []byte, articleID string) (int, string) {
	var result struct {
		CatalogScheduleResult
		Jobs []CatalogScheduleResult `json:"jobs"`
	}
	if json.Unmarshal(raw, &result) != nil {
		return http.StatusBadGateway, adminIngestUnconfirmed
	}
	if result.State == "failed" || result.State == "needs_review" {
		return http.StatusConflict, adminIngestBlocked
	}
	if articleID != "" {
		if !commerceUUID(result.JobID) || result.CanonicalArticleID == nil || *result.CanonicalArticleID != articleID {
			return http.StatusBadGateway, adminIngestUnconfirmed
		}
		switch result.State {
		case "queued", "fetching_source", "normalizing", "rewriting", "validating", "publishing":
			return http.StatusAccepted, "Article preparation queued."
		case "completed":
			return http.StatusOK, "Article preparation finished."
		default:
			return http.StatusBadGateway, adminIngestUnconfirmed
		}
	}

	if len(result.Jobs) != 2 || result.Jobs[0].JobID == result.Jobs[1].JobID {
		return http.StatusBadGateway, adminIngestUnconfirmed
	}
	active := false
	for _, job := range result.Jobs {
		if !commerceUUID(job.JobID) || job.CanonicalArticleID != nil {
			return http.StatusBadGateway, adminIngestUnconfirmed
		}
		switch job.State {
		case "queued", "processing":
			active = true
		case "completed":
		case "failed", "needs_review":
			return http.StatusConflict, "One source needs review. Check the job list for progress."
		default:
			return http.StatusBadGateway, adminIngestUnconfirmed
		}
	}
	if active && result.State == "queued" {
		return http.StatusAccepted, "Vehicle indexing queued."
	}
	if !active && result.State == "completed" {
		return http.StatusOK, "Vehicle indexing finished."
	}
	return http.StatusBadGateway, adminIngestUnconfirmed
}
