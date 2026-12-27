package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
)

type adminKeysFixture struct {
	adminSiteFixture
	key    workshopAPIKey
	digest []byte
}

func (f *adminKeysFixture) listAPIKeys(context.Context) ([]workshopAPIKey, error) {
	return []workshopAPIKey{f.key}, nil
}

func (f *adminKeysFixture) createAPIKey(_ context.Context, actor string, input createKeyInput, prefix string, digest []byte) (workshopAPIKey, error) {
	f.key = workshopAPIKey{ID: "11111111-2222-4333-8444-555555555555", Service: input.Service, Label: input.Label, Prefix: prefix, Status: "active"}
	f.digest = digest
	return f.key, nil
}

func (f *adminKeysFixture) revokeAPIKey(_ context.Context, actor, id string, confirm bool) (workshopAPIKey, error) {
	if f.key.Managed && !confirm {
		return workshopAPIKey{}, errConfirmManagedKey
	}
	f.key.Status = "revoked"
	return f.key, nil
}

func TestWorkshopAdminKeyLifecycle(t *testing.T) {
	store := &adminKeysFixture{}
	server := NewServer(staticReadiness{})
	server.customerAuth = &customerAuthService{admin: store}
	request := func(section, body string, status int) []byte {
		t.Helper()
		method := "POST"
		if body == "" {
			method = "GET"
		}
		r := httptest.NewRequest(method, "/workshop/admin/api/"+section, strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		server.workshopAdminKeys(w, r, "owner", section)
		if w.Code != status {
			t.Fatalf("%s: got %d want %d", section, w.Code, status)
		}
		return w.Body.Bytes()
	}
	for _, input := range []string{
		`{"service":"both","label":"demo"}`,
		`{"service":"bankone","label":" "}`,
		`{"service":"banktwo","label":"demo","expires_at":"2000-01-01T00:00:00Z"}`,
		`{"service":"banktwo","label":"demo","managed":true}`,
		`{"service":"bankone","label":"demo","expires_at":"invalid"}`,
	} {
		request("keys", input, 400)
	}
	if store.digest != nil {
		t.Fatal("invalid request created a key")
	}
	for _, service := range []string{"bankone", "banktwo"} {
		body := request("keys", `{"service":"`+service+`","label":"  Demo  "}`, 201)
		var response struct {
			Secret string
			Key    workshopAPIKey
		}
		if json.Unmarshal(body, &response) != nil || response.Key.Service != service || response.Key.Label != "Demo" {
			t.Fatal("invalid create response")
		}
		prefix := "adk_" + service + "_"
		raw, err := base64.RawURLEncoding.DecodeString(strings.TrimPrefix(response.Secret, prefix))
		digest := sha256.Sum256([]byte(response.Secret))
		if err != nil || len(raw) != 32 || !strings.HasPrefix(response.Secret, prefix) || !bytes.Equal(store.digest, digest[:]) {
			t.Fatal("key is incompatible with the bank verifier")
		}
		store.key.Managed = true
		request("revoke-key", `{"id":"`+store.key.ID+`"}`, 409)
		listed := request("keys", "", 200)
		revoked := request("revoke-key", `{"id":"`+store.key.ID+`","confirm_managed":true}`, 200)
		if !bytes.Contains(revoked, []byte(`"status":"revoked"`)) {
			t.Fatal("revocation did not return key status")
		}
		for _, result := range [][]byte{listed, revoked} {
			if bytes.Contains(result, []byte(response.Secret)) || bytes.Contains(result, []byte("digest")) || bytes.Contains(result, []byte("secret")) {
				t.Fatal("key material was disclosed after issuance")
			}
		}
	}
}
