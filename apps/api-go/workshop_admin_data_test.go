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
	args, err := adminListArgs(nil, nil)
	if err != nil || args[0].([]string) == nil || len(args[0].([]string)) != 0 {
		t.Fatalf("empty search = %#v, %v", args, err)
	}
	args, err = adminListArgs(url.Values{
		"q": {"2021  BMW"}, "offset": {"25"}, "status": {"indexed"},
		"provider": {"banktwo"}, "vehicle": {"ABCDEF12-3456-4000-9000-123456789ABC"},
	}, []string{"indexed"})
	if err != nil || !slices.Equal(args[0].([]string), []string{"%2021%", "%BMW%"}) ||
		args[1] != "banktwo" || args[2] != "abcdef12-3456-4000-9000-123456789abc" || args[3] != "indexed" || args[4] != 25 {
		t.Fatalf("filtered search = %#v, %v", args, err)
	}
	args, err = adminListArgs(url.Values{"q": {`10% a_b c\d`}}, nil)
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
	for _, status := range []string{"attention", "active", "history"} {
		_, err := server.workshopAdminData(context.Background(), "jobs", url.Values{"status": {status}})
		if !errors.Is(err, ErrCatalogNotFound) {
			t.Errorf("valid jobs status %q rejected before catalog lookup: %v", status, err)
		}
	}
}

// The same owner can be selected again after a later article request. A
// catalog job, in contrast, must still own its original scope generation.
func TestWorkshopAdminJobDispositions(t *testing.T) {
	pool := openSelectorTestPool(t)
	rows, err := pool.Query(context.Background(), `
        WITH labels(id,label) AS (VALUES (1,'Vehicle')),
        vehicles(vehicle_id,model_year,make,model) AS (VALUES (1,2021,'BMW','430i')),
        canonical_articles(canonical_article_id,current_job_id,request_generation,membership_status,takedown_status,vehicle_configuration_id,title,current_source_revision_id) AS (
            VALUES (1,2,3,'active','active',1,'Brakes',1), (2,3,0,'retired','active',1,'Oil',2),
                   (3,4,0,'active','active',1,'Tires',3), (4,7,0,'active','active',1,'Battery',4)
        ), catalog_article_provider_scopes(catalog_provider_scope_id,current_job_id,generation,vehicle_configuration_id) AS (
            VALUES (1,5,0,1), (2,6,1,1)
        ), source_fetch_jobs AS (
            SELECT fixture.*, 1 AS canonical_vehicle_id, 'bankone' AS provider_slug,
                   0 AS request_generation, 1 AS retry_count, 2 AS max_attempts,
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
                (8,'legacy_batch',NULL,NULL,'failed',NULL,false,NULL,'{"rewrite_failure":{"code":"secret"}}')
            ) fixture(source_fetch_job_id,job_kind,canonical_article_id,catalog_provider_scope_id,
                      status,error_code,retryable,next_attempt_at,checkpoint)
        ), jobs AS (`+adminJobRowsSQL+`)
        SELECT id,disposition,detail,`+adminAttentionSQL+` FROM jobs ORDER BY id`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	type result struct {
		id                  int
		disposition, detail string
		attention           bool
	}
	var got []result
	for rows.Next() {
		var item result
		if err := rows.Scan(&item.id, &item.disposition, &item.detail, &item.attention); err != nil {
			t.Fatal(err)
		}
		got = append(got, item)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	want := []result{
		{1, "history", "MERCURY_HTTP_ERROR HTTP 402", false},
		{2, "current", "MERCURY_HTTP_ERROR HTTP 402", true},
		{3, "history", "", false},
		{4, "waiting_model", "", false},
		{5, "retry_scheduled", "", false},
		{6, "history", "", false},
		{7, "current", "MERCURY_OUTPUT_TRUNCATED", true},
		{8, "history", "", false},
	}
	if !slices.Equal(got, want) {
		t.Errorf("admin jobs = %#v, want %#v", got, want)
	}
}
