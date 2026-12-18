package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const adminReviewTestID = "32c09a94-80a6-4ede-9709-069f485ecad2"

func requestAdminReview(s *Server, method, query, actor, decision, id, reason string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, "/reviews"+query, nil)
	rec := httptest.NewRecorder()
	s.workshopAdminReviews(rec, req, actor, decision, id, reason)
	return rec
}

func TestWorkshopAdminReviewsList(t *testing.T) {
	store := newMemorySourceReviewStore()
	s := &Server{sourceReviews: store}
	store.put(SourceReviewItemRecord{
		SourceReviewItemID: adminReviewTestID, ItemKind: "conflict", ReasonCode: "article_similarity",
		Status: "pending", CreatedAt: "2026-08-19 14:03:02.79721+02",
		UpdatedAt: "2026-08-19T14:04:12Z", ItemKey: "private-item",
		SourceSnapshotIDs: []string{"private-snapshot"}, EvidenceIDs: []string{"private-a", "private-b"},
		Payload: map[string]any{"source_uri": "https://private.example", "similarity": 0.987, "catalog_article_id": "private-id"},
	})
	store.put(SourceReviewItemRecord{
		SourceReviewItemID: "0b55130d-055a-44d3-b301-2a3f6a9bb824", ItemKind: "quarantine", Status: "approved",
		ReviewerID: "private-account", ReviewReason: "private-note", ReasonCode: "private-data",
		Payload: map[string]any{"catalog_article_id": adminReviewTestID, "similarity": 1.2},
	})
	for _, tc := range []struct {
		query string
		want  workshopReviewSummary
	}{
		{"", workshopReviewSummary{
			ID: adminReviewTestID, Kind: "conflict", ReasonCode: "article_similarity", Status: "pending",
			CreatedAt: "2026-08-19T12:03:02Z", UpdatedAt: "2026-08-19T14:04:12Z",
			Snapshots: 1, Evidence: 2, Similarity: new(0.987),
		}},
		{"?status=approved", workshopReviewSummary{
			ID: "0b55130d-055a-44d3-b301-2a3f6a9bb824", Kind: "quarantine", Status: "approved",
			ReasonCode: "source_review", ArticleID: adminReviewTestID,
		}},
	} {
		rec := requestAdminReview(s, http.MethodGet, tc.query, "reviewer", "", "", "")
		expected, err := json.Marshal(map[string]any{"items": []workshopReviewSummary{tc.want}, "has_more": false})
		if err != nil {
			t.Fatal(err)
		}
		if rec.Code != http.StatusOK || strings.TrimSpace(rec.Body.String()) != string(expected) {
			t.Fatalf("%s: got %d %s, want %s", tc.query, rec.Code, rec.Body.String(), expected)
		}
	}
	for i := 0; i < workshopReviewLimit; i++ {
		store.put(SourceReviewItemRecord{
			SourceReviewItemID: fmt.Sprintf("00000000-0000-0000-0000-%012d", i), ItemKind: "quarantine", Status: "pending",
		})
	}
	rec := requestAdminReview(s, http.MethodGet, "?limit=5000", "reviewer", "", "", "")
	var result struct {
		Items   []workshopReviewSummary `json:"items"`
		HasMore bool                    `json:"has_more"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil || len(result.Items) != workshopReviewLimit || !result.HasMore {
		t.Fatalf("unexpected page: %d items, has_more %v, err %v", len(result.Items), result.HasMore, err)
	}
}

func TestWorkshopAdminReviewsDecision(t *testing.T) {
	store := newMemorySourceReviewStore()
	store.put(SourceReviewItemRecord{SourceReviewItemID: adminReviewTestID, Status: "pending"})
	s := &Server{sourceReviews: store}
	for _, tc := range []struct {
		actor, decision, reason string
		want                    int
	}{
		{"", "approve", "checked", http.StatusForbidden},
		{"admin", "approved", "checked", http.StatusUnprocessableEntity},
		{"admin", "approve", "  ", http.StatusUnprocessableEntity},
		{"admin", "approve", "a\x00b", http.StatusUnprocessableEntity},
		{"admin", "approve", strings.Repeat("é", 501), http.StatusUnprocessableEntity},
		{"admin", "reject", "  wrong model  ", http.StatusOK},
		{"admin", "reject", "wrong model", http.StatusOK},
		{"admin", "reject", "different reason", http.StatusConflict},
		{"other", "reject", "wrong model", http.StatusConflict},
		{"admin", "approve", "changed my mind", http.StatusConflict},
	} {
		rec := requestAdminReview(s, http.MethodPost, "", tc.actor, tc.decision, adminReviewTestID, tc.reason)
		var response map[string]string
		if err := json.Unmarshal(rec.Body.Bytes(), &response); err != nil || rec.Code != tc.want || len(response) != 1 || response["message"] == "" {
			t.Fatalf("%s %s: got %d %s, want %d with a message", tc.actor, tc.decision, rec.Code, rec.Body, tc.want)
		}
	}
	got, err := store.Get(adminReviewTestID, Principal{})
	if err != nil || got.Status != "rejected" || got.ReviewerID != "admin" || got.ReviewReason != "wrong model" {
		t.Fatalf("unexpected saved review: %+v, err %v", got, err)
	}
	rec := requestAdminReview(s, http.MethodGet, "", "admin", "", "", "")
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"items":[]`) {
		t.Fatalf("expected empty pending queue, got %d %s", rec.Code, rec.Body)
	}
}
func TestWorkshopAdminReviewsApprove(t *testing.T) {
	store := newMemorySourceReviewStore()
	s := &Server{sourceReviews: store}
	reason := strings.Repeat("é", 500)
	approve := func(id string) int {
		return requestAdminReview(s, http.MethodPost, "", "admin", "approve", id, reason).Code
	}
	if got := approve(""); got != http.StatusUnprocessableEntity {
		t.Fatalf("empty ID: got %d", got)
	}
	if got := approve(adminReviewTestID); got != http.StatusNotFound {
		t.Fatalf("missing record: got %d", got)
	}
	store.put(SourceReviewItemRecord{SourceReviewItemID: adminReviewTestID, Status: "pending"})
	if got := approve(adminReviewTestID); got != http.StatusOK {
		t.Fatalf("approved: got %d", got)
	}
	item, err := store.Get(adminReviewTestID, Principal{})
	if err != nil || item.Status != "approved" || item.ReviewerID != "admin" || item.ReviewReason != reason {
		t.Fatalf("approval did not persist: %+v, err %v", item, err)
	}
}
