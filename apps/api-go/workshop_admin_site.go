package main

import (
	"bytes"
	"context"
	"html"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type workshopAdminAccess struct {
	Admin bool `json:"admin"`
	Setup bool `json:"setup"`
}

type workshopSite struct {
	Version     int64     `json:"version"`
	Heading     string    `json:"heading"`
	Description string    `json:"description"`
	Notice      string    `json:"notice"`
	PublishedAt time.Time `json:"published_at"`
}

type workshopAdminStore interface {
	access(context.Context, string) (workshopAdminAccess, error)
	claim(context.Context, string, []byte) (bool, error)
	revisions(context.Context, int) ([]workshopSite, error)
	publish(context.Context, string, workshopSite) (bool, error)
}

type postgresWorkshopAdmin struct{ pool *pgxpool.Pool }

func (db *postgresWorkshopAdmin) access(ctx context.Context, account string) (a workshopAdminAccess, err error) {
	err = db.pool.QueryRow(ctx, `SELECT COALESCE(account_id = $1::uuid, false),
        account_id IS NULL AND invite_hash IS NOT NULL AND invite_expires_at > now()
        FROM workshop_owner WHERE singleton`, account).Scan(&a.Admin, &a.Setup)
	return
}

func (db *postgresWorkshopAdmin) claim(ctx context.Context, account string, digest []byte) (bool, error) {
	tag, err := db.pool.Exec(ctx, `UPDATE workshop_owner SET account_id=$1::uuid, claimed_at=now(),
        invite_hash=NULL, invite_expires_at=NULL
        WHERE singleton AND account_id IS NULL AND invite_hash=$2 AND invite_expires_at > now()
        AND EXISTS (SELECT FROM customer_accounts WHERE customer_account_id=$1 AND status='active')`, account, digest)
	return tag.RowsAffected() == 1, err
}

func (db *postgresWorkshopAdmin) revisions(ctx context.Context, limit int) ([]workshopSite, error) {
	rows, err := db.pool.Query(ctx, `SELECT version, heading, description, notice, published_at
        FROM workshop_site_revisions ORDER BY version DESC LIMIT $1`, limit)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, pgx.RowToStructByPos[workshopSite])
}

func (db *postgresWorkshopAdmin) publish(ctx context.Context, actor string, site workshopSite) (bool, error) {
	// A stale tab or concurrent publisher can never overwrite a newer version.
	tag, err := db.pool.Exec(ctx, `INSERT INTO workshop_site_revisions(version, heading, description, notice, published_by)
        SELECT $1::bigint+1, $2, $3, $4, $5::uuid
        WHERE $1 = (SELECT max(version) FROM workshop_site_revisions)
          AND EXISTS (SELECT FROM workshop_owner WHERE account_id=$5)
        ON CONFLICT (version) DO NOTHING`, site.Version, site.Heading, site.Description, site.Notice, actor)
	return tag.RowsAffected() == 1, err
}

func (site *workshopSite) validate() bool {
	site.Heading = strings.TrimSpace(site.Heading)
	site.Description = strings.TrimSpace(site.Description)
	site.Notice = strings.TrimSpace(site.Notice)
	valid := func(value string, limit int) bool {
		return utf8.ValidString(value) && utf8.RuneCountInString(value) <= limit && !strings.ContainsFunc(value, unicode.IsControl)
	}
	return site.Version >= 0 && site.Heading != "" && site.Description != "" &&
		valid(site.Heading, 80) && valid(site.Description, 200) && valid(site.Notice, 240)
}

func (s *Server) publicWorkshopSite(ctx context.Context) workshopSite {
	if s.customerAuth == nil || s.customerAuth.admin == nil {
		return workshopSite{}
	}
	// Keep the embedded homepage usable if a database read is slow.
	ctx, cancel := context.WithTimeout(ctx, workshopInitialYearsTimeout)
	defer cancel()
	rows, err := s.customerAuth.admin.revisions(ctx, 1)
	if err != nil || len(rows) == 0 {
		return workshopSite{}
	}
	return rows[0]
}

func (site workshopSite) render(document []byte) []byte {
	intro := `<h1 id="page-title">Workshop manuals</h1>
            <p>Find repair procedures, diagrams and service schedules for your vehicle.</p>`
	replacement := `<h1 id="page-title">` + html.EscapeString(site.Heading) + `</h1>
            <p>` + html.EscapeString(site.Description) + `</p>`
	document = bytes.Replace(document, []byte(intro), []byte(replacement), 1)
	if site.Notice != "" {
		notice := `<aside class="site-notice" aria-label="Workshop notice">` + html.EscapeString(site.Notice) + `</aside>`
		document = bytes.Replace(document, []byte("<!-- Workshop site notice -->"), []byte(notice), 1)
	}
	return document
}
