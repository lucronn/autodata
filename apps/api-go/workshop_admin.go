package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"strings"
	"time"
)

const adminBase = "/workshop/admin"

func (s *Server) mountWorkshopAdmin(mux *http.ServeMux) {
	for _, asset := range []struct{ path, name, contentType string }{
		{"", "index.html", "text/html"},
		{"/{$}", "index.html", "text/html"},
		{"/admin.css", "admin.css", "text/css"},
		{"/admin.mjs", "admin.mjs", "text/javascript"},
		{"/changes.mjs", "changes.mjs", "text/javascript"},
	} {
		mux.HandleFunc("GET "+adminBase+asset.path, func(w http.ResponseWriter, r *http.Request) {
			body, err := dashboardFiles.ReadFile("workshop-admin/" + asset.name)
			if err != nil {
				http.NotFound(w, r)
				return
			}
			w.Header().Set("X-Robots-Tag", "noindex, nofollow")
			w.Header().Set("X-Content-Type-Options", "nosniff")
			w.Header().Set("Referrer-Policy", "no-referrer")
			w.Header().Set("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")
			w.Header().Set("Cache-Control", "private, no-store")
			w.Header().Set("Content-Type", asset.contentType+"; charset=utf-8")
			_, _ = w.Write(body)
		})
	}
	mux.HandleFunc(adminBase+"/api/{section}", s.workshopAdminHTTP)
}

func adminMessage(w http.ResponseWriter, status int, message string) {
	writeJSON(w, status, map[string]string{"message": message})
}

func adminUnavailable(w http.ResponseWriter) {
	adminMessage(w, 503, "Workshop data is temporarily unavailable. Try again.")
}

func adminInput(w http.ResponseWriter, r *http.Request, input any) bool {
	contentType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || contentType != "application/json" {
		adminMessage(w, 415, "Send a JSON request.")
		return false
	}
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192))
	decoder.DisallowUnknownFields()
	if decoder.Decode(input) != nil || decoder.Decode(new(any)) != io.EOF {
		adminMessage(w, 400, "Check the form and try again.")
		return false
	}
	return true
}

func (s *Server) workshopAdminHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "private, no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if r.Method != http.MethodGet && r.Method != http.MethodPost {
		w.Header().Set("Allow", "GET, POST")
		adminMessage(w, 405, "Unsupported method.")
		return
	}
	auth := s.customerAuth
	if auth == nil || auth.config.Mode != "firebase" {
		adminMessage(w, 401, "Sign in with Google to continue.")
		return
	}
	principal, err := auth.Authenticate(r)
	if err != nil {
		auth.writeError(w, r, err)
		return
	}
	actor := principal.CustomerAccountID
	if auth.config.ProjectID == "" || principal.FirebaseProjectID != auth.config.ProjectID ||
		principal.FirebaseUID == "" || actor == "" {
		auth.writeError(w, r, ErrCustomerBlocked)
		return
	}
	if auth.admin == nil {
		adminUnavailable(w)
		return
	}
	section := r.PathValue("section")
	if r.Method == http.MethodPost && r.URL.RawQuery != "" {
		adminMessage(w, 400, "Unexpected request parameters.")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	access, err := auth.admin.access(ctx, actor)
	if err != nil {
		adminUnavailable(w)
		return
	}
	if section == "access" && r.Method == http.MethodGet {
		writeJSON(w, 200, access)
		return
	}
	if section == "claim" && r.Method == http.MethodPost && access.Setup {
		var input struct {
			Code string `json:"code"`
		}
		if !adminInput(w, r, &input) {
			return
		}
		code := strings.TrimSpace(input.Code)
		if len(code) != 43 {
			adminMessage(w, 400, "Enter the full setup code.")
			return
		}
		digest := sha256.Sum256([]byte(code))
		ok, err := auth.admin.claim(ctx, actor, digest[:])
		if err != nil {
			adminUnavailable(w)
			return
		}
		if !ok {
			adminMessage(w, 409, "The setup code is invalid or has expired.")
			return
		}
		adminMessage(w, 200, "Administrator access activated.")
		return
	}
	if !access.Admin {
		auth.writeError(w, r, ErrCustomerBlocked)
		return
	}
	if r.Method == http.MethodPost {
		s.workshopAdminAction(w, r.WithContext(ctx), actor, section)
		return
	}
	switch section {
	case "keys":
		s.workshopAdminKeys(w, r.WithContext(ctx), actor, section)
	case "compare":
		s.workshopAdminCompare(w, r.WithContext(ctx))
	case "figure":
		s.workshopAdminFigure(w, r.WithContext(ctx))
	case "reviews":
		s.workshopAdminReviews(w, r.WithContext(ctx), actor, "", "", "")
	case "site":
		versions, err := auth.admin.revisions(ctx, 10)
		if err != nil || len(versions) == 0 {
			adminUnavailable(w)
			return
		}
		writeJSON(w, 200, map[string]any{"versions": versions, "simulation": s.workshopSimulation, "test_checkout": s.workshopTestCheckout})
	case "overview", "vehicles", "articles", "jobs":
		filters, valid := commerceQuery(r, "q", "vehicle", "offset", "status", "provider")
		if !valid {
			adminMessage(w, 400, "Invalid filters.")
			return
		}
		data, err := s.workshopAdminData(ctx, section, filters)
		if errors.Is(err, ErrInvalidRequest) {
			adminMessage(w, 400, "Check your search and filters.")
			return
		}
		if err != nil {
			adminUnavailable(w)
			return
		}
		writeJSON(w, 200, data)
	default:
		http.NotFound(w, r)
	}
}

func (s *Server) workshopAdminAction(w http.ResponseWriter, r *http.Request, actor, section string) {
	switch section {
	case "keys", "revoke-key":
		s.workshopAdminKeys(w, r, actor, section)
	case "index", "prepare":
		var input struct {
			Vehicle string `json:"vehicle_id"`
			Article string `json:"article_id"`
		}
		if !adminInput(w, r, &input) {
			return
		}
		s.workshopAdminIngest(w, r, actor, section, input.Vehicle, input.Article)
	case "reviews":
		var input struct{ ID, Decision, Reason string }
		if !adminInput(w, r, &input) {
			return
		}
		s.workshopAdminReviews(w, r, actor, input.Decision, input.ID, input.Reason)
	case "site":
		var input struct {
			Version                      *int64 `json:"version"`
			Heading, Description, Notice string
		}
		if !adminInput(w, r, &input) {
			return
		}
		site := workshopSite{Heading: input.Heading, Description: input.Description, Notice: input.Notice}
		if input.Version == nil || *input.Version < 0 || !site.validate() {
			adminMessage(w, 400, "Enter a heading, description and an optional single-line notice within the character limits.")
			return
		}
		site.Version = *input.Version
		changed, err := s.customerAuth.admin.publish(r.Context(), actor, site)
		if err != nil {
			adminUnavailable(w)
			return
		}
		if !changed {
			adminMessage(w, 409, "The site changed in another tab. Refresh before publishing.")
			return
		}
		adminMessage(w, 200, "Published to Workshop.")
	default:
		http.NotFound(w, r)
	}
}
