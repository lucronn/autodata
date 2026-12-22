package main

import (
	"context"
	"errors"
	"net/url"
	"slices"
	"strings"
	"testing"
)

func TestWorkshopAdminListFilters(t *testing.T) {
	// Empty searches must use an empty PostgreSQL array. A NULL operand to
	// ILIKE ALL would silently hide every row on the initial dashboard page.
	args, err := adminListArgs("vehicles", nil, nil)
	if err != nil || args[0].([]string) == nil || len(args[0].([]string)) != 0 {
		t.Fatalf("empty search = %#v, %v", args, err)
	}
	args, err = adminListArgs("vehicles", url.Values{
		"q": {"2021  BMW"}, "offset": {"25"}, "status": {"indexed"},
		"provider": {"banktwo"}, "vehicle": {"ABCDEF12-3456-4000-9000-123456789ABC"},
	}, []string{"indexed"})
	if err != nil || !slices.Equal(args[0].([]string), []string{"%2021%", "%BMW%"}) ||
		args[1] != "banktwo" || args[2] != "abcdef12-3456-4000-9000-123456789abc" || args[3] != "indexed" || args[4] != 25 {
		t.Fatalf("filtered search = %#v, %v", args, err)
	}
	args, err = adminListArgs("vehicles", url.Values{"q": {`10% a_b c\d`}}, nil)
	if err != nil || !slices.Equal(args[0].([]string), []string{`%10\%%`, `%a\_b%`, `%c\\d%`}) {
		t.Fatalf("literal search = %#v, %v", args, err)
	}
}

func TestWorkshopAdminDataRejectsInvalidFiltersBeforeQuery(t *testing.T) {
	server := &Server{}
	for _, test := range []struct{ section, key, value string }{
		{"articles", "status", "failed"},
		{"vehicles", "status", "published"},
		{"jobs", "status", "empty"},
		{"jobs", "provider", "unrecognized"},
		{"vehicles", "vehicle", "2021 BMW"},
		{"articles", "offset", "-1"},
		{"articles", "offset", "twenty"},
		{"articles", "offset", "1000001"},
		{"jobs", "q", "a\x00b"},
		{"articles", "q", strings.Repeat("a", 161)},
	} {
		_, err := server.workshopAdminData(context.Background(), test.section, url.Values{test.key: {test.value}})
		if !errors.Is(err, ErrInvalidRequest) {
			t.Errorf("%s %s = %q: got %v", test.section, test.key, test.value, err)
		}
	}
}

func TestWorkshopAdminDataMissingPostgres(t *testing.T) {
	for _, store := range []CatalogStore{nil, newMemoryCatalogStore(), (*postgresCatalogStore)(nil), &postgresCatalogStore{}} {
		server := &Server{catalog: store}
		for _, section := range []string{"overview", "vehicles", "articles", "jobs"} {
			if _, err := server.workshopAdminData(context.Background(), section, nil); !errors.Is(err, ErrCatalogNotFound) {
				t.Errorf("%s with %T catalog: got %v", section, store, err)
			}
		}
	}
}

func TestWorkshopAdminHistoryFilter(t *testing.T) {
	server := &Server{}
	for _, status := range []string{"attention", "active", "waiting_model", "history"} {
		_, err := server.workshopAdminData(context.Background(), "jobs", url.Values{"status": {status}})
		if !errors.Is(err, ErrCatalogNotFound) {
			t.Errorf("valid jobs status %q rejected before catalog lookup: %v", status, err)
		}
	}
}

func TestWorkshopAdminArticleFilters(t *testing.T) {
	pool := openSelectorTestPool(t)
	const query = `
        WITH labels(id,label) AS (VALUES (NULL::uuid,'Vehicle')),
        vehicles(vehicle_id,model_year,make,model) AS (VALUES (1,2013,'Mazda','3')),
        scores(job,revision,phrases,fields,passages) AS (VALUES
            (1,1,10,NULL::jsonb,NULL::jsonb), (2,2,10,'[]',NULL), (3,3,0,NULL,NULL), (4,99,10,NULL,NULL),
            (5,5,10,'["summary"]',NULL), (6,6,10,NULL,'[]'), (7,7,10,NULL,'["/blocks/0/text"]')
        ), canonical_articles AS (
            SELECT ('00000000-0000-4000-8000-00000000000'||job)::uuid AS canonical_article_id, 1 AS vehicle_id, NULL::uuid AS vehicle_configuration_id,
                'bankone' AS provider_slug, 'active' AS membership_status, 'active' AS takedown_status, 'Oil pump' AS title,
                job AS current_job_id, job AS current_source_revision_id, job AS current_canonical_revision_id, now() AS updated_at
            FROM scores
        ), source_fetch_jobs AS (
            SELECT job AS source_fetch_job_id, ('00000000-0000-4000-8000-00000000000'||job)::uuid AS canonical_article_id, job AS source_revision_id,
                jsonb_build_object('workshop_quality',jsonb_strip_nulls(jsonb_build_object(
                    'revision_id',revision,'phrases',phrases,'fields_below_minimum',fields,
                    'passages_below_minimum',passages,'below_minimum',job IN (5,7)))) AS checkpoint
            FROM scores
        ), ` + adminArticleMatchesSQL + `
        SELECT count(*) FROM (SELECT * FROM matches OFFSET $5) page`
	const first = "00000000-0000-4000-8000-000000000001"
	for _, test := range []struct {
		search, provider, status string
		want                     int
	}{
		{"Mazda pump", "", "", 7},
		{"", "", "overall_only", 1},
		{"", "", "unscored", 1},
		{"", "", "below_target", 2},
		{" " + first + " ", "bankone", "overall_only", 1},
		{first, "banktwo", "", 0},
		{first, "", "unscored", 0},
		{"00000000", "", "", 0},
	} {
		args, err := adminListArgs("articles", url.Values{"q": {test.search}, "provider": {test.provider}, "status": {test.status}}, []string{test.status})
		if err != nil {
			t.Fatal(err)
		}
		var count int
		err = pool.QueryRow(context.Background(), query, args...).Scan(&count)
		if err != nil || count != test.want {
			t.Fatalf("article filters %+v matched %d, %v", test, count, err)
		}
	}
}

func TestWorkshopAdminJobStatusFilters(t *testing.T) {
	pool := openSelectorTestPool(t)
	var mismatches int
	err := pool.QueryRow(context.Background(), `
        SELECT count(*) FROM (VALUES
            ('history','failed','history'),
            ('history','completed','history'),
            ('retry_scheduled','failed','active'),
            ('waiting_model','failed','waiting_model'),
            ('current','pending','active'),
            ('current','processing','active'),
            ('current','failed','failed'),
            ('current','dead_letter','dead_letter'),
            ('current','needs_review','needs_review'),
            ('current','completed','completed')
        ) jobs(disposition,status,expected)
        WHERE (`+adminJobFilterSQL+`) IS DISTINCT FROM expected`).Scan(&mismatches)
	if err != nil || mismatches != 0 {
		t.Fatalf("job status filter mismatches = %d, %v", mismatches, err)
	}
}

// The same owner can be selected again after a later article request. A
// catalog job, in contrast, must still own its original scope generation.
func TestWorkshopAdminJobDispositions(t *testing.T) {
	pool := openSelectorTestPool(t)
	rows, err := pool.Query(context.Background(), `
        WITH labels(id,label) AS (VALUES (1,'Vehicle')),
        vehicles(vehicle_id,model_year,make,model) AS (VALUES (1,2021,'BMW','430i')),
        canonical_articles AS (
            SELECT fixture.*, 1 AS vehicle_id, 'bankone' AS provider_slug,
                   1 AS current_canonical_revision_id, 'original' AS target_rewrite_profile_version,
                   'normal' AS target_normalization_version, 'vehicle' AS source_vehicle_ref, 'article' AS source_article_ref
            FROM (VALUES (1,2,3,'active','active',1,'Brakes',1), (2,3,0,'retired','active',1,'Oil',2),
                   (3,4,0,'active','active',1,'Tires',3), (4,7,0,'active','active',1,'Battery',4),
                   (5,9,0,'active','active',1,'Oil filter',5), (6,10,0,'active','active',1,'Headlight',6),
                   (7,11,0,'active','active',1,'Battery cable',7)
            ) fixture(canonical_article_id,current_job_id,request_generation,membership_status,
                      takedown_status,vehicle_configuration_id,title,current_source_revision_id)
        ), catalog_article_provider_scopes(catalog_provider_scope_id,current_job_id,generation,vehicle_configuration_id) AS (
            VALUES (1,5,0,1), (2,6,1,1)
        ), source_fetch_jobs AS (
            SELECT fixture.*, 1 AS canonical_vehicle_id, 'bankone' AS provider_slug,
                   0 AS request_generation, 1 AS retry_count, 2 AS max_attempts,
                   'original' AS rewrite_profile_version, 'normal' AS normalization_version,
                   'vehicle' AS source_vehicle_ref, 'article' AS source_article_ref,
                   1 AS source_revision_id, NULL::text AS transformation_key,
                   'rewriting' AS phase, now() AS updated_at
            FROM (VALUES
                (1,'article',1,NULL,'dead_letter','MODEL_TRANSPORT_FAILED',false,NULL,
                    '{"rewrite_failure":{"code":"MERCURY_HTTP_ERROR","diagnostics":{"http_status":402}}}'::jsonb),
                (2,'article',1,NULL,'dead_letter','MODEL_TRANSPORT_FAILED',false,NULL,
                    '{"rewrite_failure":{"code":"MERCURY_HTTP_ERROR","diagnostics":{"http_status":402,"private":"secret"}}}'),
                (3,'article',2,NULL,'needs_review','CONTENT_REVIEW_REQUIRED',false,NULL,'{}'),
                (4,'article',3,NULL,'failed','MODEL_NOT_CONFIGURED',true,NULL,'{"awaiting_model_configuration":true}'),
                (5,'catalog_index',NULL,1,'failed','RATE_LIMITED',true,now(),'{}'),
                (6,'catalog_index',NULL,2,'failed','RATE_LIMITED',true,now(),'{}'),
                (7,'article',4,NULL,'needs_review','REWRITE_RESPONSE_INVALID',false,NULL,
                    '{"rewrite_failure":{"code":"MERCURY_OUTPUT_TRUNCATED"}}'),
                (8,'legacy_batch',NULL,NULL,'failed',NULL,false,NULL,'{"rewrite_failure":{"code":"secret"}}'),
                (9,'article',5,NULL,'dead_letter','MODEL_PAYMENT_REQUIRED',false,NULL,
                    '{"rewrite_failure":{"code":"OPENAI_INSUFFICIENT_QUOTA","diagnostics":{"http_status":429,"private":"secret"}}}'),
                (10,'article',6,NULL,'dead_letter','MODEL_ACCESS_DENIED',false,NULL,
                    '{"rewrite_failure":{"code":"OPENAI_HTTP_ERROR","diagnostics":{"http_status":403}}}'),
                (11,'article',7,NULL,'dead_letter','MODEL_RATE_LIMITED',false,NULL,
                    '{"rewrite_failure":{"code":"OPENAI_HTTP_ERROR","diagnostics":{"http_status":429}}}')
            ) fixture(source_fetch_job_id,job_kind,canonical_article_id,catalog_provider_scope_id,
                      status,error_code,retryable,next_attempt_at,checkpoint)
        ), canonical_article_rewrite_attempts(source_fetch_job_id,provider,model,lease_token,attempt_number,dispatched_at) AS (
            VALUES (1,'inception','mercury-2',1,1,now()), (2,'inception','mercury-3',1,1,now()),
                   (7,'inception','mercury-3',1,1,now()), (8,'secret','secret',1,1,now()),
                   (9,'inception','mercury-3',1,1,now()), (9,'openai','gpt-6.1-terra',2,1,now()),
                   (9,'inception','mercury-3',3,1,NULL), (10,'openai','gpt-6.1-terra',1,1,now()),
                   (11,'openai','gpt-6.1-terra',1,1,now())
        ), jobs AS (`+adminJobRowsSQL+`)
        SELECT id,disposition,detail,rewrite_model,`+adminAttentionSQL+` FROM jobs ORDER BY id`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	type result struct {
		id                         int
		disposition, detail, model string
		attention                  bool
	}
	var got []result
	for rows.Next() {
		var item result
		if err := rows.Scan(&item.id, &item.disposition, &item.detail, &item.model, &item.attention); err != nil {
			t.Fatal(err)
		}
		got = append(got, item)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	want := []result{
		{1, "history", "MERCURY_HTTP_ERROR HTTP 402", "Inception Mercury", false},
		{2, "current", "MERCURY_HTTP_ERROR HTTP 402", "Inception Mercury 3", true},
		{3, "history", "", "", false},
		{4, "waiting_model", "", "", false},
		{5, "retry_scheduled", "", "", false},
		{6, "history", "", "", false},
		{7, "current", "MERCURY_OUTPUT_TRUNCATED", "Inception Mercury 3", true},
		{8, "history", "", "", false},
		{9, "current", "OPENAI_INSUFFICIENT_QUOTA HTTP 429", "OpenAI GPT-6.1 Terra", true},
		{10, "current", "OPENAI_HTTP_ERROR HTTP 403", "OpenAI GPT-6.1 Terra", true},
		{11, "current", "OPENAI_HTTP_ERROR HTTP 429", "OpenAI GPT-6.1 Terra", true},
	}
	if !slices.Equal(got, want) {
		t.Errorf("admin jobs = %#v, want %#v", got, want)
	}
}

func TestWorkshopAdminStagedArticleJobs(t *testing.T) {
	pool := openSelectorTestPool(t)
	const query = `
        WITH labels(id,label) AS (VALUES (1,'Vehicle')),
        vehicles(vehicle_id,model_year,make,model) AS (VALUES (1,2021,'BMW','430i'), (2,2021,'BMW','330i')),
        canonical_articles AS (
            SELECT 1 AS canonical_article_id, 1 AS vehicle_configuration_id, 'Brakes' AS title,
                   1 AS vehicle_id, 'bankone' AS provider_slug,
                   'active' AS membership_status, 'active' AS takedown_status,
                   'vehicle' AS source_vehicle_ref, 'article' AS source_article_ref,
                   3 AS request_generation, 10 AS current_job_id, 20 AS current_source_revision_id,
                   30 AS current_canonical_revision_id, 'original' AS target_rewrite_profile_version,
                   'normal' AS target_normalization_version
        ), catalog_article_provider_scopes(catalog_provider_scope_id,current_job_id,generation,vehicle_configuration_id) AS (
            VALUES (1,1,0,1)
        ), source_fetch_jobs AS (
            SELECT fixture.*, 1 AS canonical_article_id, NULL::int AS catalog_provider_scope_id,
                   'article' AS job_kind,
                   'vehicle' AS source_vehicle_ref, 'article' AS source_article_ref, 'normal' AS normalization_version,
                   'key' AS transformation_key, 1 AS max_attempts, 0 AS retry_count, NULL::timestamptz AS next_attempt_at,
                   status='failed' AS retryable, CASE WHEN status='failed' THEN 'MODEL_NOT_CONFIGURED' END AS error_code,
                   'rewriting' AS phase, now() AS updated_at
            FROM (VALUES
                (10,'completed',2,20,'original',1,'bankone','{}'::jsonb),
                (11,$1::text,$2::int,$3::int,$4::text,$7::int,$8::text,
                    jsonb_build_object('source_bound_rewrite',
                        '{"version":1,"source_revision_id":"20","prior_generation":2,"prior_job_id":"10",
                          "prior_canonical_revision_id":"30","prior_rewrite_profile":"original",
                          "source_observation_id":"observation"}'::jsonb
                        || CASE WHEN $9::boolean THEN jsonb_build_object(
                            'correction_job_id', '9', 'correction_evidence_hash', repeat('a',64),
                            'draft_format', 'published-passages-v2',
                            'publication_patch', '{"targets":["/blocks/0/text"]}'::jsonb
                        ) ELSE '{}'::jsonb END
                        || $5::jsonb)
                    || $6::jsonb)
            ) fixture(source_fetch_job_id,status,request_generation,source_revision_id,rewrite_profile_version,
                      canonical_vehicle_id,provider_slug,checkpoint)
        ), canonical_article_rewrite_attempts(source_fetch_job_id,provider,model,lease_token,attempt_number,dispatched_at) AS (
            VALUES (11,'openai','gpt-6.1-terra',1,1,now())
        ), jobs AS (` + adminJobRowsSQL + `)
        SELECT published.disposition, published.article_id, staged.disposition, staged.article_id IS NOT NULL, staged.attention
        FROM jobs published
        JOIN (SELECT *, ` + adminAttentionSQL + ` AS attention FROM jobs) staged ON staged.id=11
        WHERE published.id=10`
	const v4 = "full-prose-auto-v4"
	const v7 = "full-prose-auto-v7"
	const v8 = "full-prose-auto-v8"
	const v10 = "full-prose-auto-v10"
	type scenario struct {
		status                                   string
		generation, source                       int
		profile, marker, checkpoint, disposition string
		attention                                bool
	}
	check := func(tc scenario, vehicle int, provider string, withCorrection bool) {
		t.Helper()
		var published, staged string
		var articleID int
		var compare, attention bool
		err := pool.QueryRow(context.Background(), query, tc.status, tc.generation, tc.source, tc.profile,
			tc.marker, tc.checkpoint, vehicle, provider, withCorrection).Scan(&published, &articleID, &staged, &compare, &attention)
		if err != nil {
			t.Fatal(err)
		}
		if published != "current" || articleID != 1 || staged != tc.disposition || compare != (tc.disposition != "history") || attention != tc.attention {
			t.Errorf("%+v vehicle=%d provider=%s correction=%t: published=%s article=%d staged=%s compare=%t attention=%t",
				tc, vehicle, provider, withCorrection, published, articleID, staged, compare, attention)
		}
	}
	for _, tc := range []scenario{
		{"pending", 3, 20, v4, "{}", "{}", "current", false},
		{"processing", 3, 20, v4, "{}", "{}", "current", false},
		{"failed", 3, 20, v4, "{}", `{"awaiting_model_configuration":true}`, "waiting_model", false},
		{"failed", 3, 20, v4, "{}", "{}", "current", true},
		{"needs_review", 3, 20, v4, "{}", "{}", "current", true},
		{"dead_letter", 3, 20, v4, "{}", "{}", "current", true},
		{"completed", 3, 20, v4, "{}", "{}", "history", false},
		{"failed", 2, 20, v4, "{}", "{}", "history", false},
		{"failed", 3, 21, v4, `{"source_revision_id":"21"}`, "{}", "history", false},
		{"failed", 3, 20, "full-prose-auto-v3", "{}", "{}", "history", false},
		{"failed", 3, 20, v4, `{"version":2}`, "{}", "history", false},
		{"failed", 3, 20, v4, `{"source_revision_id":"21"}`, "{}", "history", false},
		{"failed", 3, 20, v4, `{"prior_generation":1}`, "{}", "history", false},
		{"failed", 3, 20, v4, `{"prior_job_id":"9"}`, "{}", "history", false},
		{"failed", 3, 20, v4, `{"prior_canonical_revision_id":"31"}`, "{}", "history", false},
		{"failed", 3, 20, v4, `{"prior_rewrite_profile":"stale"}`, "{}", "history", false},
		{"failed", 3, 20, v4, "{}", `{"staged_media_refresh":{}}`, "history", false},
		{"failed", 3, 20, v4, "{}", `{"new_article_rollout":{}}`, "history", false},
		{"failed", 3, 20, v4, "{}", `{"source_bound_rewrite":null}`, "history", false},
	} {
		check(tc, 1, "bankone", false)
		if tc.profile == v4 {
			// All staged profiles must match the same live publication and generation.
			for _, profile := range []string{v7, v8, v10} {
				tc.profile = profile
				check(tc, 1, "bankone", true)
			}
		}
	}
	for _, profile := range []string{v4, v7, v8, v10} {
		mismatch := scenario{"failed", 3, 20, profile, "{}", "{}", "history", false}
		check(mismatch, 2, "bankone", profile != v4)
		check(mismatch, 1, "banktwo", profile != v4)
	}

	// A correction needs its own evidence. A held-draft profile cannot take
	// ownership of a published article by supplying those fields.
	invalid := scenario{"needs_review", 3, 20, v7, "{}", "{}", "history", false}
	check(invalid, 1, "bankone", false)
	for _, marker := range []string{
		`{"correction_job_id":null}`,
		`{"correction_evidence_hash":null}`,
		`{"correction_evidence_hash":"a1b2"}`,
		`{"correction_evidence_hash":"` + strings.Repeat("g", 64) + `"}`,
		`{"publication_patch":null}`,
		`{"publication_patch":{}}`,
		`{"publication_patch":{"targets":"/blocks/0/text"}}`,
	} {
		for _, profile := range []string{v7, v8, v10} {
			invalid.profile, invalid.marker = profile, marker
			check(invalid, 1, "bankone", true)
		}
	}
	for _, profile := range []string{"full-prose-auto-v6", "full-prose-auto-v9", "full-prose-auto-v11"} {
		invalid.profile, invalid.marker = profile, "{}"
		check(invalid, 1, "bankone", true)
	}
}

func TestWorkshopAdminRewriteAlert(t *testing.T) {
	pool := openSelectorTestPool(t)
	const query = `WITH canonical_article_rewrite_attempts AS (
	    SELECT provider, error_code, response_hash, now() AS dispatched_at,
	           now() - age * interval '1 minute' AS completed_at
	    FROM (VALUES
	        (1,'openai','MODEL_PAYMENT_REQUIRED',NULL,61),
	        (2,'inception','MODEL_PAYMENT_REQUIRED',NULL,15),
	        (3,'openai','MODEL_ACCESS_DENIED',NULL,10),
	        (4,'openai','MODEL_PAYMENT_REQUIRED',NULL,5),
	        (5,'openai','MODEL_TRANSPORT_FAILED',NULL,3),
	        (6,'openai','REWRITE_UNCHANGED','hash',1)
	    ) attempts(id,provider,error_code,response_hash,age) WHERE id <= $1
	) SELECT coalesce((` + adminRewriteAlertSQL + `), '')`
	for i, want := range []string{"", "", "MODEL_ACCESS_DENIED", "MODEL_PAYMENT_REQUIRED", "MODEL_PAYMENT_REQUIRED", ""} {
		var got string
		if err := pool.QueryRow(context.Background(), query, i+1).Scan(&got); err != nil {
			t.Fatal(err)
		}
		if got != want {
			t.Errorf("alert after attempt %d = %q, want %q", i+1, got, want)
		}
	}
}

func TestWorkshopAdminComparisonQueueState(t *testing.T) {
	pool := openSelectorTestPool(t)
	const query = `
		SELECT ` + adminComparisonStateSQL + `
		FROM (SELECT $1::text AS processing_state) c
		CROSS JOIN (SELECT 'article' AS job_kind, 'failed' AS status, $2::boolean AS retryable,
			$3::text AS error_code, $4::jsonb AS checkpoint) j`
	const waiting = `{"awaiting_model_configuration":true}`
	for _, tc := range []struct {
		state                  string
		retryable              bool
		code, checkpoint, want string
	}{
		{"failed", true, "MODEL_NOT_CONFIGURED", waiting, "waiting_model"},
		{"failed", false, "MODEL_NOT_CONFIGURED", waiting, "failed"},
		{"failed", true, "MODEL_NOT_CONFIGURED", "{}", "failed"},
		{"failed", true, "MODEL_TRANSPORT_FAILED", waiting, "failed"},
		{"needs_review", true, "MODEL_NOT_CONFIGURED", waiting, "needs_review"},
	} {
		var got string
		if err := pool.QueryRow(context.Background(), query, tc.state, tc.retryable, tc.code, tc.checkpoint).Scan(&got); err != nil {
			t.Fatal(err)
		}
		if got != tc.want {
			t.Errorf("%+v: got %q", tc, got)
		}
	}
}
