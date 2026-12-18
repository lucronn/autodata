package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
)

func adminFigureURL(article, source string, index int) string {
	return adminBase + "/api/figure?" + url.Values{
		"article": {article}, "source": {source}, "image": {strconv.Itoa(index)},
	}.Encode()
}

func validAdminFigure(image CatalogImage) bool {
	return image.Status != "unavailable" && paidCatalogAssetPattern.MatchString(paidCatalogImageAssetID(image)) &&
		localCatalogImageKeyPattern.MatchString(image.StorageKey)
}

// Recheck the comparison's current source and rights on every image read.
// The URL identifies a position in the immutable source image array.
const adminFigureSQL = `SELECT sr.source_images -> $3::integer ` + adminComparisonFromSQL +
	` AND sr.source_revision_id=$2::uuid`

func (s *Server) workshopAdminFigure(w http.ResponseWriter, r *http.Request) {
	q, valid := commerceQuery(r, "article", "source", "image")
	index, err := strconv.ParseUint(q.Get("image"), 10, 31)
	if !valid || err != nil || !commerceUUID(q.Get("article")) || !commerceUUID(q.Get("source")) {
		adminMessage(w, http.StatusBadRequest, "Invalid figure request.")
		return
	}
	store, ok := s.catalog.(*postgresCatalogStore)
	if !ok || store == nil || store.pool == nil || s.catalogImageReader == nil {
		adminUnavailable(w)
		return
	}
	var raw []byte
	err = store.pool.QueryRow(r.Context(), adminFigureSQL, q.Get("article"), q.Get("source"), int32(index)).Scan(&raw)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		adminUnavailable(w)
		return
	}
	var image CatalogImage
	if len(raw) == 0 || json.Unmarshal(raw, &image) != nil || !validAdminFigure(image) {
		http.NotFound(w, r)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 4*time.Second)
	defer cancel()
	body, media, err := s.catalogImageReader.ReadImage(ctx, image.StorageKey)
	media = strings.ToLower(strings.TrimSpace(strings.SplitN(media, ";", 2)[0]))
	if err != nil || len(body) == 0 || len(body) > catalogImageMaxBytes || !validCatalogImageMedia(body, media) {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", media)
	w.Header().Set("Content-Security-Policy", "sandbox; default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
	w.Header().Set("Cross-Origin-Resource-Policy", "same-origin")
	w.Header().Set("Referrer-Policy", "no-referrer")
	_, _ = w.Write(body)
}
