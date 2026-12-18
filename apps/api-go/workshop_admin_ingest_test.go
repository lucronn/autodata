package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
)

const (
	ingestConfigID   = "11111111-1111-4111-8111-111111111111"
	ingestVehicleID  = "22222222-2222-4222-8222-222222222222"
	ingestArticleID  = "33333333-3333-4333-8333-333333333333"
	ingestJobOne     = "44444444-4444-4444-8444-444444444444"
	ingestJobTwo     = "55555555-5555-4555-8555-555555555555"
	ingestIndexAck   = `{"state":"queued","jobs":[{"job_id":"` + ingestJobOne + `","state":"queued"},{"job_id":"` + ingestJobTwo + `","state":"completed"}]}`
	ingestArticleAck = `{"state":"queued","job_id":"` + ingestJobOne + `","canonical_article_id":"` + ingestArticleID + `"}`
)

type adminIngestFixture struct {
	CatalogStore
	fakeIngestionClient
	headers http.Header
	blocked bool
	err     error
}

func (f *adminIngestFixture) adminIngestTarget(_ context.Context, cfg, article string) (string, bool, error) {
	if cfg != ingestConfigID || (article != "" && article != ingestArticleID) {
		return "", false, pgx.ErrNoRows
	}
	return ingestVehicleID, !f.blocked, f.err
}

func (f *adminIngestFixture) Do(r *http.Request, path string, body []byte, key string) (int, []byte, error) {
	f.headers = r.Header
	return f.fakeIngestionClient.Do(r, path, body, key)
}

func (f *adminIngestFixture) submit(t *testing.T, action, cfg, article string, want int) {
	t.Helper()
	s := &Server{catalog: f, ingestionClient: f}
	r := httptest.NewRequest(http.MethodPost, "/", nil)
	r.Header.Set("X-Autodata-Owner-Id", "untrusted")
	r.Header.Set("X-Autodata-Organization-Id", "untrusted")
	w := httptest.NewRecorder()
	s.workshopAdminIngest(w, r, "admin", action, cfg, article)
	var reply map[string]string
	if w.Code != want || json.Unmarshal(w.Body.Bytes(), &reply) != nil || len(reply) != 1 || reply["message"] == "" ||
		strings.Contains(w.Body.String(), "private") || strings.Contains(w.Body.String(), ingestJobOne) {
		t.Fatalf("response = %d %s, want %d and safe message", w.Code, w.Body, want)
	}
}

func TestWorkshopAdminIngestSchedulesExactScope(t *testing.T) {
	for _, tc := range []struct{ action, article, ack string }{
		{"index", "", ingestIndexAck},
		{"prepare", ingestArticleID, ingestArticleAck},
	} {
		t.Run(tc.action, func(t *testing.T) {
			f := &adminIngestFixture{}
			f.status, f.responseBody = http.StatusAccepted, []byte(tc.ack)
			f.submit(t, tc.action, ingestConfigID, tc.article, http.StatusAccepted)
			if f.headers.Get("X-Autodata-Owner-Id") != "" || f.headers.Get("X-Autodata-Organization-Id") != "" {
				t.Fatal("forwarded client-supplied identity")
			}
			payload := map[string]any{"scope": "articles", "vehicle_id": ingestVehicleID, "vehicle_configuration_id": ingestConfigID}
			if tc.article != "" {
				payload["scope"] = "article"
				payload["canonical_article_id"] = tc.article
			}
			key, body, err := catalogHydrationRequest(payload)
			if err != nil || f.path != "/v1/catalog/ensure" || string(f.body) != string(body) || f.idempotencyKey != key {
				t.Fatalf("unexpected ingestion request %q %s %q", f.path, f.body, f.idempotencyKey)
			}
		})
	}
}

func TestWorkshopAdminIngestRejectsBeforeDispatch(t *testing.T) {
	for _, tc := range []struct {
		name, action, cfg, article string
		status                     int
	}{
		{"unsupported action", "retry", ingestConfigID, "", 400},
		{"mixed targets", "index", ingestConfigID, ingestArticleID, 400},
		{"missing article", "prepare", ingestConfigID, "", 400},
		{"bad article", "prepare", ingestConfigID, "invalid", 400},
		{"bad vehicle", "index", "invalid", "", 400},
		{"base vehicle", "index", ingestVehicleID, "", 404},
		{"other configuration", "prepare", ingestConfigID, ingestJobOne, 404},
		{"blocked source", "index", ingestConfigID, "", 409},
		{"existing job", "prepare", ingestConfigID, ingestArticleID, 409},
		{"failed read", "index", ingestConfigID, "", 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := &adminIngestFixture{blocked: tc.status == 409}
			if tc.status == 503 {
				f.err = errors.New("private database details")
			}
			f.submit(t, tc.action, tc.cfg, tc.article, tc.status)
			if f.path != "" {
				t.Fatal("ineligible request reached ingestion")
			}
		})
	}
}

func TestWorkshopAdminIngestRequiresDurableAcknowledgement(t *testing.T) {
	for _, tc := range []struct {
		name, action, article, ack string
		upstream, status           int
	}{
		{"missing jobs", "index", "", `{"state":"queued"}`, 202, 502},
		{"duplicate jobs", "index", "", strings.ReplaceAll(ingestIndexAck, ingestJobTwo, ingestJobOne), 202, 502},
		{"source failed", "index", "", strings.ReplaceAll(ingestIndexAck, "completed", "failed"), 202, 409},
		{"wrong article", "prepare", ingestArticleID, strings.ReplaceAll(ingestArticleAck, ingestArticleID, ingestJobTwo), 202, 502},
		{"blocked article", "prepare", ingestArticleID, `{"error":"private"}`, 409, 409},
		{"worker failed", "index", "", "private", 500, 502},
		{"completed concurrently", "index", "", strings.ReplaceAll(ingestIndexAck, "queued", "completed"), 200, 200},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := &adminIngestFixture{}
			f.status, f.responseBody = tc.upstream, []byte(tc.ack)
			f.submit(t, tc.action, ingestConfigID, tc.article, tc.status)
		})
	}
}
