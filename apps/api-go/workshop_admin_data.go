package main

import (
	"context"
	"encoding/json"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Each dashboard response is one snapshot. Keep job checkpoints, source
// locators, documents and account data out of the response by construction.
func (s *Server) workshopAdminData(ctx context.Context, section string, q url.Values) (any, error) {
	var query string
	var statuses []string
	switch section {
	case "overview":
		query = adminOverviewSQL
	case "vehicles":
		query = adminVehiclesSQL
		statuses = []string{"indexed", "empty", "failed", "captured"}
	case "articles":
		query = adminArticlesSQL
		statuses = []string{"indexed", "captured", "published", "below_target", "unscored", "overall_only"}
	case "jobs":
		query = adminJobsSQL
		statuses = []string{"attention", "active", "waiting_model", "completed", "dead_letter", "needs_review", "failed", "history"}
	default:
		return nil, ErrCatalogNotFound
	}

	var args []any
	if statuses != nil {
		var err error
		args, err = adminListArgs(section, q, statuses)
		if err != nil {
			return nil, err
		}
	}
	store, ok := s.catalog.(*postgresCatalogStore)
	if !ok || store == nil || store.pool == nil {
		return nil, ErrCatalogNotFound
	}
	var result json.RawMessage
	if err := store.pool.QueryRow(ctx, query, args...).Scan(&result); err != nil {
		return nil, err
	}
	return result, nil
}

func adminListArgs(section string, q url.Values, statuses []string) ([]any, error) {
	offset := 0
	if raw := q.Get("offset"); raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil || n < 0 || n > 1000000 {
			return nil, ErrInvalidRequest
		}
		offset = n
	}
	status, provider := q.Get("status"), q.Get("provider")
	if status != "" && !slices.Contains(statuses, status) {
		return nil, ErrInvalidRequest
	}
	if provider != "" && provider != "bankone" && provider != "banktwo" {
		return nil, ErrInvalidRequest
	}
	vehicle := strings.ToLower(q.Get("vehicle"))
	if vehicle != "" && !commerceUUID(vehicle) {
		return nil, ErrInvalidRequest
	}

	search := q.Get("q")
	if !utf8.ValidString(search) || strings.ContainsRune(search, 0) || utf8.RuneCountInString(search) > 160 {
		return nil, ErrInvalidRequest
	}
	words := strings.Fields(search)
	escape := strings.NewReplacer(`\`, `\\`, "%", `\%`, "_", `\_`)
	patterns := make([]string, len(words))
	for i, word := range words {
		patterns[i] = "%" + escape.Replace(word) + "%"
	}
	args := []any{patterns, provider, vehicle, status, offset}
	if section == "articles" {
		id := strings.ToLower(strings.TrimSpace(search))
		if !commerceUUID(id) {
			id = ""
		}
		args = append(args, id)
	}
	return args, nil
}

const adminLabelsSQL = `
    SELECT vc.vehicle_configuration_id AS id,
           concat_ws(' ', vib.model_year, vib.make, vib.model, nullif(btrim(vc.trim),''),
                     nullif(btrim(vib.body_style),''), nullif(btrim(vib.drivetrain),''),
                     vc.engine_displacement_l::text || ' L', nullif(btrim(vc.engine_variant),'')) AS label,
           greatest(vc.updated_at, vib.updated_at) AS updated_at
    FROM vehicle_configurations vc
    JOIN vehicle_identity_bases vib USING (vehicle_identity_base_id)
    WHERE vib.region='US' AND vib.reviewer_state<>'rejected' AND vc.reviewer_state<>'rejected'
      AND ` + catalogModelIdentityFilter

const adminArticleCountsSQL = `
    SELECT vehicle_configuration_id AS id, provider_slug AS provider, count(*) AS articles,
           count(current_source_revision_id) AS captured,
           count(current_canonical_revision_id) AS published, max(updated_at) AS updated_at
    FROM canonical_articles
    WHERE membership_status='active' AND takedown_status='active'
    GROUP BY vehicle_configuration_id, provider_slug`

const adminAttentionSQL = `disposition='current' AND status IN ('dead_letter','needs_review','failed')`

// A published article keeps its completed job while a replacement reserves
// the next generation. Match the worker's staged ownership checks for both
// the queue and Compare. Other jobs still need the article's current_job_id,
// even if that job was reused from a different generation.
const adminArticleJobOwnerSQL = `
    j.job_kind='article' AND a.membership_status='active' AND a.takedown_status='active'
    AND (a.current_job_id=j.source_fetch_job_id OR (
        (j.rewrite_profile_version='full-prose-auto-v4' OR (
            j.rewrite_profile_version IN ('full-prose-auto-v7','full-prose-auto-v8','full-prose-auto-v10')
            AND j.checkpoint->'source_bound_rewrite'->>'correction_job_id' IS NOT NULL
            AND j.checkpoint->'source_bound_rewrite'->>'correction_evidence_hash' ~ '^[a-f0-9]{64}$'
            AND jsonb_typeof(j.checkpoint #> '{source_bound_rewrite,publication_patch,targets}')='array'
        ))
        AND j.status IN ('pending','processing','failed','needs_review','dead_letter')
        AND j.max_attempts=1 AND j.transformation_key IS NOT NULL
        AND j.request_generation=a.request_generation AND j.request_generation>0
        AND j.normalization_version=a.target_normalization_version
        AND j.canonical_vehicle_id=a.vehicle_id AND j.provider_slug=a.provider_slug
        AND j.source_vehicle_ref=a.source_vehicle_ref AND j.source_article_ref=a.source_article_ref
        AND j.source_revision_id=a.current_source_revision_id
        AND a.current_job_id IS NOT NULL AND a.current_canonical_revision_id IS NOT NULL
        AND NOT (j.checkpoint ? 'new_article_rollout' OR j.checkpoint ? 'staged_media_refresh')
        AND j.checkpoint->'source_bound_rewrite' @> jsonb_build_object(
            'version',1, 'source_revision_id',j.source_revision_id::text,
            'prior_generation',a.request_generation-1, 'prior_job_id',a.current_job_id::text,
            'prior_canonical_revision_id',a.current_canonical_revision_id::text,
            'prior_rewrite_profile',a.target_rewrite_profile_version)
    ))`

// A retained source can wait for a model slot with a retryable failure.
const adminWaitingModelSQL = `
    j.job_kind='article' AND j.status='failed' AND j.retryable
    AND j.error_code='MODEL_NOT_CONFIGURED'
    AND j.checkpoint @> '{"awaiting_model_configuration":true}'::jsonb`

const adminJobRowsSQL = `
    SELECT j.source_fetch_job_id AS id, j.job_kind AS kind, j.provider_slug AS provider,
           j.status, j.phase, coalesce(j.error_code,'') AS error,
           CASE
             WHEN attempt.provider='openai' AND attempt.model='gpt-6.1-terra' THEN 'OpenAI GPT-6.1 Terra'
             WHEN attempt.provider='inception' AND attempt.model='mercury-3' THEN 'Inception Mercury 3'
             WHEN attempt.provider='inception' THEN 'Inception Mercury'
             ELSE ''
           END AS rewrite_model,
           CASE
             WHEN j.job_kind='legacy_batch' THEN 'history'
             WHEN j.job_kind='article' AND ownership.article_job IS NOT TRUE THEN 'history'
             WHEN j.job_kind='catalog_index' AND (
                 sc.current_job_id IS DISTINCT FROM j.source_fetch_job_id
                 OR sc.generation IS DISTINCT FROM j.request_generation
             ) THEN 'history'
             WHEN ` + adminWaitingModelSQL + ` THEN 'waiting_model'
             WHEN j.status='failed' AND j.retryable AND j.retry_count<j.max_attempts
                 AND j.next_attempt_at IS NOT NULL THEN 'retry_scheduled'
             ELSE 'current'
           END AS disposition,
           CASE
             WHEN j.status NOT IN ('dead_letter','needs_review','failed') THEN ''
             WHEN j.checkpoint #>> '{rewrite_failure,code}' IN (
                 'MERCURY_HTTP_ERROR','OPENAI_HTTP_ERROR','OPENAI_INSUFFICIENT_QUOTA'
             ) THEN
                 concat_ws(' ', j.checkpoint #>> '{rewrite_failure,code}',
                     CASE WHEN j.checkpoint #>> '{rewrite_failure,diagnostics,http_status}' ~ '^[1-5][0-9]{2}$'
                          THEN 'HTTP ' || (j.checkpoint #>> '{rewrite_failure,diagnostics,http_status}') END)
             WHEN j.checkpoint #>> '{rewrite_failure,code}' IN (
                 'MERCURY_TIMEOUT','MERCURY_CONNECTION_ERROR','MERCURY_OUTPUT_TRUNCATED',
                 'MERCURY_WIRE_LIMIT','MERCURY_ENVELOPE_JSON_INVALID','MERCURY_ENVELOPE_INVALID',
                 'MERCURY_CONTENT_INVALID','MERCURY_CONTENT_JSON_INVALID','MERCURY_CONTENT_NOT_OBJECT',
                 'OPENAI_TIMEOUT','OPENAI_CONNECTION_ERROR','OPENAI_OUTPUT_TRUNCATED','OPENAI_FINISH_INVALID',
                 'OPENAI_WIRE_LIMIT','OPENAI_ENVELOPE_JSON_INVALID','OPENAI_ENVELOPE_INVALID',
                 'OPENAI_CONTENT_INVALID','OPENAI_CONTENT_JSON_INVALID','OPENAI_CONTENT_NOT_OBJECT','OPENAI_REFUSAL',
                 'REWRITE_STORAGE_PROJECTION_INVALID','REWRITE_STORAGE_BINDING_INVALID','REWRITE_RESPONSE_LIMIT'
             ) THEN j.checkpoint #>> '{rewrite_failure,code}'
             ELSE ''
           END AS detail,
           coalesce(a.vehicle_configuration_id::text, sc.vehicle_configuration_id::text, '') AS vehicle_id,
           coalesce(l.label, concat_ws(' ', v.model_year, v.make, v.model)) AS vehicle,
           CASE WHEN ownership.article_job AND a.current_source_revision_id IS NOT NULL
                THEN a.canonical_article_id END AS article_id,
           coalesce(a.title,'') AS title, j.updated_at
    FROM source_fetch_jobs j
    JOIN vehicles v ON v.vehicle_id=j.canonical_vehicle_id
    LEFT JOIN canonical_articles a USING (canonical_article_id)
    CROSS JOIN LATERAL (SELECT ` + adminArticleJobOwnerSQL + ` AS article_job) ownership
    LEFT JOIN catalog_article_provider_scopes sc USING (catalog_provider_scope_id)
    LEFT JOIN labels l ON l.id=coalesce(a.vehicle_configuration_id, sc.vehicle_configuration_id)
    LEFT JOIN (
        SELECT DISTINCT ON (source_fetch_job_id) source_fetch_job_id, provider, model
        FROM canonical_article_rewrite_attempts
        WHERE dispatched_at IS NOT NULL
        ORDER BY source_fetch_job_id, lease_token DESC, attempt_number DESC
    ) attempt ON attempt.source_fetch_job_id=j.source_fetch_job_id`

// Match the worker's account cooldown. A subsequent reply clears the alert
// even when the resulting draft still needs review.
const adminRewriteAlertSQL = `
    SELECT CASE WHEN response_hash IS NULL THEN error_code END
    FROM canonical_article_rewrite_attempts
    WHERE provider='openai' AND dispatched_at IS NOT NULL
      AND completed_at>statement_timestamp()-interval '1 hour'
      AND (error_code IN ('MODEL_PAYMENT_REQUIRED','MODEL_ACCESS_DENIED') OR response_hash IS NOT NULL)
    ORDER BY completed_at DESC, dispatched_at DESC LIMIT 1`

const adminOverviewSQL = `
WITH labels AS (` + adminLabelsSQL + `),
counts AS (` + adminArticleCountsSQL + `),
jobs AS (` + adminJobRowsSQL + `),
attention AS (
    SELECT * FROM jobs WHERE ` + adminAttentionSQL + `
), sources AS (
    SELECT p.provider, coalesce(c.vehicles,0) AS vehicles, coalesce(c.articles,0) AS articles,
           coalesce(c.captured,0) AS captured, coalesce(c.published,0) AS published,
           coalesce(j.failed,0) AS failed, greatest(j.updated_at,c.updated_at,s.updated_at) AS updated_at
    FROM (VALUES ('bankone'),('banktwo')) p(provider)
    LEFT JOIN (
        SELECT provider, count(l.id) AS vehicles, sum(articles) AS articles,
               sum(captured) AS captured, sum(published) AS published, max(c.updated_at) AS updated_at
        FROM counts c LEFT JOIN labels l USING (id) GROUP BY provider
    ) c USING (provider)
    LEFT JOIN (
        SELECT provider, count(*) FILTER (WHERE ` + adminAttentionSQL + `) AS failed,
               max(updated_at) AS updated_at
        FROM jobs GROUP BY provider
    ) j USING (provider)
    LEFT JOIN (
        SELECT provider_slug AS provider, max(updated_at) AS updated_at
        FROM catalog_article_provider_scopes GROUP BY provider_slug
    ) s USING (provider)
), recent AS (
    SELECT * FROM jobs ORDER BY updated_at DESC, id LIMIT 6
)
SELECT json_build_object(
    'vehicles', (SELECT count(*) FROM labels),
    'indexed', (SELECT count(DISTINCT id) FROM counts JOIN labels USING (id)),
    'articles', sum(articles), 'captured', sum(captured), 'published', sum(published),
    'attention', (SELECT count(*) FROM attention),
    'waiting_model', (SELECT count(*) FROM jobs WHERE disposition='waiting_model'),
    'rewrite_alert', (` + adminRewriteAlertSQL + `),
    'model_failures', (SELECT count(*) FROM attention WHERE error IN (
        'MODEL_TRANSPORT_FAILED','MODEL_PAYMENT_REQUIRED','MODEL_ACCESS_DENIED','MODEL_RATE_LIMITED','MODEL_CONFIGURATION_INVALID')),
    'payment_required', (SELECT count(*) FROM attention WHERE error='MODEL_PAYMENT_REQUIRED'
                         OR (error='MODEL_TRANSPORT_FAILED' AND detail='MERCURY_HTTP_ERROR HTTP 402')),
    'sources', json_agg(sources ORDER BY provider),
    'recent', (SELECT coalesce(json_agg(recent), '[]') FROM recent)
) FROM sources`

const adminVehiclesSQL = `
WITH labels AS (` + adminLabelsSQL + `),
counts AS (` + adminArticleCountsSQL + `),
inventory AS (
    SELECT coalesce(c.id, sc.vehicle_configuration_id) AS id,
           coalesce(c.provider, sc.provider_slug) AS provider, coalesce(sc.status,'indexed') AS status,
           coalesce(c.articles,0) AS articles, c.captured, c.published,
           CASE WHEN sc.error_code ~ '^[A-Z][A-Z0-9_]{0,95}$' THEN sc.error_code ELSE '' END AS error,
           greatest(sc.updated_at, c.updated_at) AS updated_at
    FROM counts c FULL JOIN catalog_article_provider_scopes sc
      ON sc.vehicle_configuration_id=c.id AND sc.provider_slug=c.provider
), coverage AS (
    SELECT id, sum(articles) AS indexed, sum(captured) AS captured, sum(published) AS published,
           bool_or(status IN ('failed','partial','needs_review','not_configured')) AS failed,
           max(updated_at) AS updated_at,
           json_agg(json_build_object('provider',provider, 'status',status, 'articles',articles,
                    'error',error, 'updated_at',updated_at) ORDER BY provider) AS sources
    FROM inventory WHERE id IS NOT NULL AND ($2='' OR provider=$2) GROUP BY id
), matches AS (
    SELECT l.id, l.label, coalesce(c.indexed,0) AS indexed, coalesce(c.captured,0) AS captured,
           coalesce(c.published,0) AS published, greatest(l.updated_at,c.updated_at) AS updated_at,
           coalesce(c.sources,'[]') AS sources
    FROM labels l LEFT JOIN coverage c USING (id)
    WHERE l.label ILIKE ALL ($1::text[]) AND ($2='' OR c.id IS NOT NULL)
      AND ($3='' OR l.id=nullif($3,'')::uuid)
      AND ($4='' OR ($4='indexed' AND c.indexed>0) OR ($4='empty' AND coalesce(c.indexed,0)=0)
          OR ($4='failed' AND c.failed) OR ($4='captured' AND c.captured>0))
), page AS (
    SELECT * FROM matches ORDER BY (indexed>0) DESC, updated_at DESC, id LIMIT 25 OFFSET $5
), items AS (
    SELECT p.*, target.id IS NOT NULL AS eligible, coalesce(target.ready,false) AS can_index
    FROM page p
    LEFT JOIN LATERAL (
        SELECT cfg.id, ` + adminIndexReadySQL + ` AS ready
        FROM (` + adminIngestConfigurationSQL + `) cfg
        LEFT JOIN catalog_article_provider_scopes sc ON sc.scope_key='configuration:'||cfg.id::text
        LEFT JOIN source_fetch_jobs j ON j.source_fetch_job_id=sc.current_job_id
        WHERE cfg.id=p.id GROUP BY cfg.id
    ) target ON true
)
SELECT json_build_object('total',(SELECT count(*) FROM matches),
    'items',coalesce(json_agg(items ORDER BY (indexed>0) DESC, updated_at DESC, id),'[]')) FROM items`

// An article ID opens one exact result. All other searches match title
// and vehicle words. Both paths apply the same scope and status filters.
const adminArticleMatchesSQL = `
matches AS (
    SELECT a.canonical_article_id AS id, a.updated_at
    FROM canonical_articles a
    JOIN vehicles v USING (vehicle_id)
    LEFT JOIN labels l ON l.id=a.vehicle_configuration_id
    WHERE a.membership_status='active' AND a.takedown_status='active'
      AND ($6='' OR a.canonical_article_id=nullif($6,'')::uuid)
      AND ($2='' OR a.provider_slug=$2)
      AND ($3='' OR a.vehicle_configuration_id=nullif($3,'')::uuid)
      AND ($4='' OR ($4='published' AND a.current_canonical_revision_id IS NOT NULL)
          OR ($4='captured' AND a.current_source_revision_id IS NOT NULL AND a.current_canonical_revision_id IS NULL)
          OR ($4='indexed' AND a.current_source_revision_id IS NULL)
          OR ($4 IN ('below_target','unscored','overall_only') AND a.current_canonical_revision_id IS NOT NULL AND EXISTS (
              SELECT 1 FROM source_fetch_jobs j WHERE j.source_fetch_job_id=a.current_job_id
                AND j.canonical_article_id=a.canonical_article_id AND j.source_revision_id=a.current_source_revision_id
                AND j.checkpoint #>> '{workshop_quality,revision_id}'=a.current_canonical_revision_id::text
                AND (($4='below_target' AND j.checkpoint #>> '{workshop_quality,below_minimum}'='true')
                  OR ($4='unscored' AND j.checkpoint #>> '{workshop_quality,phrases}'='0')
                  OR ($4='overall_only' AND j.checkpoint #>> '{workshop_quality,phrases}' ~ '^[1-9][0-9]*$'
                      AND j.checkpoint #>> '{workshop_quality,fields_below_minimum}' IS NULL
                      AND j.checkpoint #>> '{workshop_quality,passages_below_minimum}' IS NULL)))))
      AND ($6<>'' OR cardinality($1::text[])=0 OR
           concat_ws(' ', coalesce(l.label,concat_ws(' ',v.model_year,v.make,v.model)),a.title) ILIKE ALL ($1))
)`

const adminArticlesSQL = `
WITH labels AS MATERIALIZED (` + adminLabelsSQL + `),
` + adminArticleMatchesSQL + `, page AS (
    SELECT * FROM matches ORDER BY updated_at DESC, id LIMIT 25 OFFSET $5
), items AS (
    SELECT p.id, coalesce(a.vehicle_configuration_id::text,'') AS vehicle_id,
           coalesce(l.label, concat_ws(' ', v.model_year, v.make, v.model)) AS vehicle,
           coalesce(a.title,'') AS title, a.provider_slug AS provider,
           CASE WHEN a.current_canonical_revision_id IS NOT NULL THEN 'published'
                WHEN a.current_source_revision_id IS NOT NULL THEN 'captured' ELSE 'indexed' END AS status,
           a.current_job_id IS NOT NULL AS has_job,
           EXISTS (SELECT 1 FROM (` + adminIngestConfigurationSQL + `) cfg
                   WHERE cfg.id=a.vehicle_configuration_id) AND ` + adminPrepareArticleSQL + ` AS can_prepare,
           p.updated_at
    FROM page p
    JOIN canonical_articles a ON a.canonical_article_id=p.id
    JOIN vehicles v USING (vehicle_id)
    LEFT JOIN labels l ON l.id=a.vehicle_configuration_id
)
SELECT json_build_object('total',(SELECT count(*) FROM matches),
    'items',coalesce(json_agg(items ORDER BY updated_at DESC, id),'[]')) FROM items`

// Filter by the same state shown on the job, even when the underlying
// attempt failed before a scheduled retry or a wait for its first rewrite.
const adminJobFilterSQL = `
    CASE WHEN disposition='retry_scheduled' THEN 'active'
         WHEN disposition<>'current' THEN disposition
         WHEN status IN ('pending','queued','processing') THEN 'active'
         ELSE status END`

const adminJobsSQL = `
WITH labels AS (` + adminLabelsSQL + `), jobs AS (` + adminJobRowsSQL + `),
matches AS (
    SELECT * FROM jobs
    WHERE concat_ws(' ',vehicle,title,error,detail,kind,phase,rewrite_model) ILIKE ALL ($1::text[])
      AND ($2='' OR provider=$2) AND ($3='' OR vehicle_id=$3)
      AND ($4='' OR $4=(` + adminJobFilterSQL + `) OR ($4='attention' AND ` + adminAttentionSQL + `))
), page AS (
    SELECT * FROM matches ORDER BY updated_at DESC, id LIMIT 25 OFFSET $5
)
SELECT json_build_object('total',(SELECT count(*) FROM matches),
    'items',coalesce(json_agg(page),'[]')) FROM page`
