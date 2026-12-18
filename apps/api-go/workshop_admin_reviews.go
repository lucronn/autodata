package main

import (
	"errors"
	"net/http"
	"strings"
	"time"
	"unicode/utf8"
)

const workshopReviewLimit = 50

type workshopReviewSummary struct {
	ID         string   `json:"id"`
	Kind       string   `json:"kind"`
	ReasonCode string   `json:"reason_code"`
	Status     string   `json:"status"`
	Snapshots  int      `json:"snapshots"`
	Evidence   int      `json:"evidence"`
	CreatedAt  string   `json:"created_at"`
	UpdatedAt  string   `json:"updated_at"`
	ArticleID  string   `json:"article_id,omitempty"`
	Similarity *float64 `json:"similarity,omitempty"`
}

// The store returns PostgreSQL timestamps as text, while memory records use RFC3339.
func workshopReviewTime(raw string) string {
	for _, layout := range []string{time.RFC3339, "2006-01-02 15:04:05-07", "2006-01-02 15:04:05-07:00"} {
		if ts, err := time.Parse(layout, raw); err == nil {
			return ts.UTC().Format(time.RFC3339)
		}
	}
	return ""
}

func summarizeWorkshopReview(item SourceReviewItemRecord) workshopReviewSummary {
	summary := workshopReviewSummary{
		ID:        item.SourceReviewItemID,
		Kind:      item.ItemKind,
		Status:    item.Status,
		Snapshots: len(item.SourceSnapshotIDs),
		Evidence:  len(item.EvidenceIDs),
		CreatedAt: workshopReviewTime(item.CreatedAt),
		UpdatedAt: workshopReviewTime(item.UpdatedAt),
	}
	// Ingestion metadata can contain source URLs, provider identifiers and free text.
	// Expose only known reason codes and the typed fields needed to assess a decision.
	switch item.ReasonCode {
	case "article_similarity", "conflicting_vehicle_dimension", "conflicting_vehicle_identity",
		"invalid_powertrain_candidate", "invalid_vehicle_identity", "no_evidence", "no_typed_candidates",
		"similar_article_requires_review", "unsupported_artifact", "unsupported_media_type",
		"vehicle_identity", "vehicle_identity_mismatch", "vehicle_identity_not_found", "ARTICLE_BINDING_REVIEW_REQUIRED":
		summary.ReasonCode = item.ReasonCode
	default:
		summary.ReasonCode = "source_review"
	}
	if id, ok := item.Payload["catalog_article_id"].(string); ok && commerceUUID(id) {
		summary.ArticleID = id
	}
	if score, ok := item.Payload["similarity"].(float64); ok && score >= 0 && score <= 1 {
		summary.Similarity = &score
	}
	return summary
}

func (s *Server) workshopAdminReviews(w http.ResponseWriter, r *http.Request, actor, decision, id, reason string) {
	if strings.TrimSpace(actor) == "" {
		adminMessage(w, http.StatusForbidden, "Sign in as an administrator to review sources.")
		return
	}
	if s.sourceReviews == nil {
		adminMessage(w, http.StatusServiceUnavailable, "Source reviews are temporarily unavailable.")
		return
	}
	// Both review stores write the principal's organization field as reviewer_id.
	principal := Principal{OrganizationID: actor}
	switch r.Method {
	case http.MethodGet:
		status := r.URL.Query().Get("status")
		if status == "" {
			status = "pending"
		}
		if status != "pending" && status != "approved" && status != "rejected" {
			adminMessage(w, http.StatusUnprocessableEntity, "Choose pending, approved or rejected reviews.")
			return
		}
		queue, err := s.sourceReviews.List(principal, status, workshopReviewLimit+1)
		if err != nil {
			adminMessage(w, http.StatusServiceUnavailable, "Source reviews could not be loaded. Try again.")
			return
		}
		count := min(len(queue.Items), workshopReviewLimit)
		items := make([]workshopReviewSummary, count)
		for i, item := range queue.Items[:count] {
			items[i] = summarizeWorkshopReview(item)
		}
		writeJSON(w, http.StatusOK, map[string]any{"items": items, "has_more": len(queue.Items) > count})
		return
	case http.MethodPost:
		if !commerceUUID(id) || (decision != "approve" && decision != "reject") {
			adminMessage(w, http.StatusUnprocessableEntity, "Choose a source review and a valid decision.")
			return
		}
	default:
		w.Header().Set("Allow", "GET, POST")
		adminMessage(w, http.StatusMethodNotAllowed, "Use GET or POST for source reviews.")
		return
	}

	reason = strings.TrimSpace(reason)
	if reason == "" || !utf8.ValidString(reason) || strings.ContainsRune(reason, 0) || utf8.RuneCountInString(reason) > 500 {
		adminMessage(w, http.StatusUnprocessableEntity, "Enter a review reason between 1 and 500 characters.")
		return
	}
	input := normalizedSourceReviewDecision(SourceReviewReviewInput{Decision: decision, Reason: reason})
	// The store locks the item and only mutates pending reviews. Treat a replay as a
	// successful retry only when the saved decision came from the same reviewer.
	item, err := s.sourceReviews.Review(id, input, principal)
	switch {
	case errors.Is(err, ErrSourceReviewNotFound):
		adminMessage(w, http.StatusNotFound, "This source review could not be found.")
	case errors.Is(err, ErrInvalidSourceReview):
		adminMessage(w, http.StatusUnprocessableEntity, "Check your decision and review reason.")
	case err != nil && !errors.Is(err, ErrSourceReviewConflict):
		adminMessage(w, http.StatusServiceUnavailable, "The review decision could not be saved. Try again.")
	case err != nil || item.Status != input.Decision || item.ReviewerID != actor || item.ReviewReason != reason:
		adminMessage(w, http.StatusConflict, "This source has already been reviewed. Refresh the queue.")
	default:
		adminMessage(w, http.StatusOK, "Source review "+item.Status+".")
	}
}
