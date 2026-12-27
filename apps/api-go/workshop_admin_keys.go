package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"net/http"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
)

// Keep the reusable response type limited to display metadata. Only the
// successful create response carries the one-time credential.
type workshopAPIKey struct {
	ID         string     `json:"id"`
	Service    string     `json:"service"`
	Label      string     `json:"label"`
	Prefix     string     `json:"prefix"`
	Status     string     `json:"status"`
	CreatedAt  time.Time  `json:"created_at"`
	ExpiresAt  *time.Time `json:"expires_at"`
	RevokedAt  *time.Time `json:"revoked_at"`
	LastUsedAt *time.Time `json:"last_used_at"`
	Managed    bool       `json:"managed"`
}

type createKeyInput struct {
	Service   string     `json:"service"`
	Label     string     `json:"label"`
	ExpiresAt *time.Time `json:"expires_at"`
}

type workshopKeyStore interface {
	listAPIKeys(context.Context) ([]workshopAPIKey, error)
	createAPIKey(context.Context, string, createKeyInput, string, []byte) (workshopAPIKey, error)
	revokeAPIKey(context.Context, string, string, bool) (workshopAPIKey, error)
}

var errConfirmManagedKey = errors.New("confirm Workshop key revocation")

func (s *Server) workshopAdminKeys(w http.ResponseWriter, r *http.Request, actor, section string) {
	if r.URL.RawQuery != "" {
		adminMessage(w, 400, "Unexpected request parameters.")
		return
	}
	store, ok := s.customerAuth.admin.(workshopKeyStore)
	if !ok {
		adminUnavailable(w)
		return
	}
	ctx := r.Context()
	if r.Method == http.MethodGet {
		keys, err := store.listAPIKeys(ctx)
		if err != nil {
			adminUnavailable(w)
			return
		}
		writeJSON(w, 200, map[string]any{"keys": keys})
		return
	}
	if section == "revoke-key" {
		var input struct {
			ID             string `json:"id"`
			ConfirmManaged bool   `json:"confirm_managed"`
		}
		if !adminInput(w, r, &input) {
			return
		}
		if !commerceUUID(input.ID) {
			adminMessage(w, 400, "Choose a valid API key.")
			return
		}
		key, err := store.revokeAPIKey(ctx, actor, input.ID, input.ConfirmManaged)
		switch {
		case errors.Is(err, pgx.ErrNoRows):
			adminMessage(w, 404, "API key not found.")
		case errors.Is(err, errConfirmManagedKey):
			adminMessage(w, 409, "Confirm that revoking this key will interrupt Workshop.")
		case err != nil:
			adminUnavailable(w)
		default:
			writeJSON(w, 200, map[string]any{"key": key})
		}
		return
	}
	var input createKeyInput
	if !adminInput(w, r, &input) {
		return
	}
	if input.Service != "bankone" && input.Service != "banktwo" {
		adminMessage(w, 400, "Choose Bank One or Bank Two.")
		return
	}
	input.Label = strings.TrimSpace(input.Label)
	if input.Label == "" || utf8.RuneCountInString(input.Label) > 100 || strings.ContainsFunc(input.Label, unicode.IsControl) ||
		strings.Contains(input.Label, "adk_bankone_") || strings.Contains(input.Label, "adk_banktwo_") {
		adminMessage(w, 400, "Enter a name of up to 100 characters without API keys.")
		return
	}
	if input.ExpiresAt != nil && !input.ExpiresAt.After(time.Now()) {
		adminMessage(w, 400, "Select a future expiration date.")
		return
	}
	// Both bank validators hash the complete service-prefixed token.
	var random [32]byte
	if _, err := rand.Read(random[:]); err != nil {
		adminUnavailable(w)
		return
	}
	prefix := "adk_" + input.Service + "_"
	secret := prefix + base64.RawURLEncoding.EncodeToString(random[:])
	digest := sha256.Sum256([]byte(secret))
	key, err := store.createAPIKey(ctx, actor, input, secret[:len(prefix)+6], digest[:])
	if err != nil {
		adminUnavailable(w)
		return
	}
	writeJSON(w, http.StatusCreated, map[string]any{"key": key, "secret": secret})
}

const workshopKeyColumns = `id::text,service,label,key_prefix,
    CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
         WHEN expires_at <= now() THEN 'expired' ELSE 'active' END,
    created_at,expires_at,revoked_at,last_used_at,workshop_managed`

func (db *postgresWorkshopAdmin) listAPIKeys(ctx context.Context) ([]workshopAPIKey, error) {
	rows, err := db.pool.Query(ctx, `SELECT `+workshopKeyColumns+` FROM managed_api_keys ORDER BY created_at DESC,id`)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, pgx.RowToStructByPos[workshopAPIKey])
}

func (db *postgresWorkshopAdmin) createAPIKey(ctx context.Context, actor string, input createKeyInput, prefix string, digest []byte) (workshopAPIKey, error) {
	// Write the audit event in the same statement. The caller can receive the
	// secret only after both inserts succeed.
	rows, err := db.pool.Query(ctx, `
        WITH issued AS (
            INSERT INTO managed_api_keys(service,label,key_prefix,key_digest,expires_at)
            SELECT $1,$2,$3,$4,$5 FROM workshop_owner WHERE account_id=$6::uuid
            RETURNING `+workshopKeyColumns+`
        ), logged AS (
            INSERT INTO managed_api_key_audit(key_id,service,action,actor)
            SELECT id::uuid,service,'created',$6::uuid::text FROM issued
        )
        SELECT * FROM issued`, input.Service, input.Label, prefix, digest, input.ExpiresAt, actor)
	if err != nil {
		return workshopAPIKey{}, err
	}
	return pgx.CollectExactlyOneRow(rows, pgx.RowToStructByPos[workshopAPIKey])
}

func (db *postgresWorkshopAdmin) revokeAPIKey(ctx context.Context, actor, id string, confirmManaged bool) (workshopAPIKey, error) {
	var key workshopAPIKey
	err := pgx.BeginFunc(ctx, db.pool, func(tx pgx.Tx) error {
		// Serialize concurrent revocations with each other and with last-use updates.
		rows, err := tx.Query(ctx, `SELECT `+workshopKeyColumns+` FROM managed_api_keys
            WHERE id=$1 AND EXISTS(SELECT FROM workshop_owner WHERE account_id=$2) FOR UPDATE`, id, actor)
		if err != nil {
			return err
		}
		key, err = pgx.CollectExactlyOneRow(rows, pgx.RowToStructByPos[workshopAPIKey])
		if err != nil || key.RevokedAt != nil {
			return err
		}
		if key.Managed && !confirmManaged {
			return errConfirmManagedKey
		}
		if err = tx.QueryRow(ctx, `UPDATE managed_api_keys SET revoked_at=clock_timestamp()
            WHERE id=$1 RETURNING revoked_at`, id).Scan(&key.RevokedAt); err != nil {
			return err
		}
		key.Status = "revoked"
		_, err = tx.Exec(ctx, `INSERT INTO managed_api_key_audit(key_id,service,action,actor)
            VALUES ($1,$2,'revoked',$3)`, id, key.Service, actor)
		return err
	})
	return key, err
}
