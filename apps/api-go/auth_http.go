package main

import (
	"context"
	"crypto/hmac"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"time"
)

const (
	workshopSessionModePreference    = "workshop-session-mode"
	workshopSessionLibraryPreference = "workshop-session-library"
	workshopSessionIndexPreference   = "workshop-session-article-index"
)

type sessionArticleIndexReader func(context.Context, Principal, string, string, catalogIndexPageRequest) (CatalogArticlesResponse, bool)
type sessionLibraryReader func(context.Context, customerSession, int) *commerceLibrary

func (s *customerAuthService) mountRoutes(mux *http.ServeMux, confirmSelectedIndex bool, firstLibrary sessionLibraryReader, firstIndex sessionArticleIndexReader) {
	mux.HandleFunc("GET /auth/config", s.publicConfig)
	mux.HandleFunc("GET /auth/session", func(w http.ResponseWriter, r *http.Request) {
		s.currentSession(w, r, firstLibrary, firstIndex)
	})
	mux.HandleFunc("POST /auth/firebase/session", func(w http.ResponseWriter, r *http.Request) {
		s.exchangeSession(w, r, confirmSelectedIndex)
	})
	mux.HandleFunc("POST /auth/logout", s.logoutSession)
}
func (s *customerAuthService) publicConfig(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	result := map[string]any{"version": "v1", "mode": s.config.Mode, "login_available": false, "providers": []string{}}
	if s.config.Mode == "firebase" {
		result["login_available"] = true
		result["providers"] = []string{"google.com"}
		result["firebase"] = map[string]string{"apiKey": s.config.APIKey, "authDomain": s.config.AuthDomain, "projectId": s.config.ProjectID, "appId": s.config.AppID}
	}
	writeJSON(w, 200, result)
}
func (s *customerAuthService) writeError(w http.ResponseWriter, r *http.Request, err error) {
	if w.Header().Get("Cache-Control") != "private, no-store" {
		w.Header().Set("Cache-Control", "no-store")
	}
	status, code, message, retryable := 401, "UNAUTHENTICATED", "Authentication is required.", false
	switch {
	case errors.Is(err, ErrCustomerDependency):
		status, code, message, retryable = 503, "AUTHENTICATION_UNAVAILABLE", "Authentication is temporarily unavailable.", true
	case errors.Is(err, ErrCustomerBlocked):
		status, code, message = 403, "FORBIDDEN", "Access is denied."
	case errors.Is(err, ErrCustomerCSRF):
		status, code, message = 403, "FORBIDDEN", "Request origin or CSRF token is invalid."
	default:
		// A speculative reader response can arrive after a new sign-in.
		if s.config.Mode == "firebase" && !wantsRetainedReaderSession(r) {
			http.SetCookie(w, customerSessionCookie("", time.Time{}, s.clock()))
		}
	}
	writeJSON(w, status, map[string]any{"error": map[string]any{"code": code, "message": message, "retryable": retryable, "request_id": requestIDFrom(r), "details": map[string]any{"login_available": s.config.Mode == "firebase"}}})
}
func (s *customerAuthService) currentSession(w http.ResponseWriter, r *http.Request, firstLibrary sessionLibraryReader, firstIndex sessionArticleIndexReader) {
	w.Header().Set("Cache-Control", "no-store")
	session, token, err := s.session(r, true)
	if err != nil {
		s.writeError(w, r, err)
		return
	}
	result := map[string]any{
		"authenticated": true,
		"roles":         []string{"dataset_viewer"},
		"expires_at":    session.ExpiresAt.UTC().Format(time.RFC3339),
		"csrf_token":    customerCSRF(token),
	}
	if s.admin != nil {
		ctx, cancel := context.WithTimeout(r.Context(), dependencyTimeout)
		access, err := s.admin.access(ctx, session.AccountID)
		cancel()
		if err == nil && access.Admin {
			result["workshop_admin"] = true
		}
	}
	if catalogReadPreferenceRequested(r, workshopSessionModePreference) {
		result["mode"] = s.config.Mode
		if catalogReadPreferenceRequested(r, workshopSessionLibraryPreference) {
			if query, ok := commerceQuery(r, "limit"); firstLibrary != nil && ok {
				if limit, valid := commerceLibraryLimit(query); valid {
					if library := firstLibrary(r.Context(), session, limit); library != nil {
						result["workshop_library"] = library
					}
				}
			}
		} else if s.config.Mode == "firebase" && firstIndex != nil && catalogReadPreferenceRequested(r, workshopSessionIndexPreference) {
			if query, ok := commerceQuery(r, "configuration_id", "region", "anchor", "offset", "category"); ok && commerceScopeValid(query.Get("configuration_id"), query.Get("region")) {
				if page, valid := parseCatalogIndexPageRequest(query); valid {
					if index, ready := firstIndex(r.Context(), session.principal(), query.Get("configuration_id"), query.Get("region"), page); ready {
						result["workshop_article_index"] = index
					}
				}
			}
		}
	}
	writeJSON(w, 200, result)
}
func (s *customerAuthService) exchangeSession(w http.ResponseWriter, r *http.Request, confirmSelectedIndex bool) {
	w.Header().Set("Cache-Control", "no-store")
	if s.config.Mode != "firebase" {
		writeJSON(w, 503, map[string]any{"error": map[string]any{"code": "AUTHENTICATION_UNAVAILABLE", "message": "Sign-in is unavailable.", "retryable": false, "request_id": requestIDFrom(r), "details": map[string]any{"login_available": false}}})
		return
	}
	if !s.validOrigin(r) || r.Header.Get("X-Autodata-Session-Exchange") != "1" {
		s.writeError(w, r, ErrCustomerCSRF)
		return
	}
	if len(r.Header.Values("Authorization")) != 0 {
		s.writeError(w, r, ErrUnauthenticated)
		return
	}
	contentType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || contentType != "application/json" {
		writeAPIError(w, r, 415, "INVALID_REQUEST", "JSON is required.", false)
		return
	}
	var input struct {
		IDToken string `json:"id_token"`
	}
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 32*1024))
	decoder.DisallowUnknownFields()
	err = decoder.Decode(&input)
	if err == nil {
		var trailing any
		if decoder.Decode(&trailing) != io.EOF {
			err = errors.New("trailing JSON")
		}
	}
	if err != nil || input.IDToken == "" {
		status := 400
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			status = 413
		}
		writeAPIError(w, r, status, "INVALID_REQUEST", "Invalid sign-in request.", false)
		return
	}
	if s.verifier == nil || s.store == nil {
		s.writeError(w, r, ErrCustomerDependency)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	identity, err := s.verifier.VerifyLogin(ctx, input.IDToken)
	if err != nil {
		s.writeError(w, r, err)
		return
	}
	now := s.clock()
	if identity.ProjectID != s.config.ProjectID || identity.UID == "" || identity.AuthTime <= 0 || identity.AuthTime < now.Unix()-300 || identity.AuthTime > now.Unix()+60 || identity.IssuedAt < now.Unix()-300 || identity.IssuedAt > now.Unix()+60 || identity.Expires <= now.Unix() {
		s.writeError(w, r, ErrUnauthenticated)
		return
	}
	// Audience membership is server configuration, after normal token verification
	// and before any account/session rotation or session token allocation.
	if !s.config.allowsTester(identity.ProjectID, identity.UID) {
		s.writeError(w, r, ErrCustomerBlocked)
		return
	}
	token, hash, err := newCustomerSessionToken()
	if err != nil {
		s.writeError(w, r, ErrCustomerDependency)
		return
	}
	_, oldHash, _ := customerRequestToken(r)
	expires := now.Add(customerSessionLifetime)
	if _, err = s.store.Rotate(ctx, identity, hash, oldHash, now, expires); err != nil {
		s.writeError(w, r, err)
		return
	}
	http.SetCookie(w, customerSessionCookie(token, expires, now))
	if confirmSelectedIndex && catalogReadPreferenceRequested(r, selectedIndexSessionPreference) {
		w.Header().Set("Preference-Applied", selectedIndexSessionPreference)
		w.Header().Set("X-CSRF-Token", customerCSRF(token))
	}
	w.WriteHeader(204)
}
func (s *customerAuthService) logoutSession(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	_, token, err := s.session(r, false)
	if err != nil {
		s.writeError(w, r, err)
		return
	}
	if !s.validOrigin(r) || !hmac.Equal([]byte(r.Header.Get("X-CSRF-Token")), []byte(customerCSRF(token))) {
		s.writeError(w, r, ErrCustomerCSRF)
		return
	}
	_, hash, err := customerRequestToken(r)
	if err != nil {
		s.writeError(w, r, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	if err = s.store.Revoke(ctx, hash, s.clock()); err != nil {
		s.writeError(w, r, err)
		return
	}
	http.SetCookie(w, customerSessionCookie("", time.Time{}, s.clock()))
	w.WriteHeader(204)
}
