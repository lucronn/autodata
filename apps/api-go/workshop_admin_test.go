package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

type adminSiteFixture struct {
	invite []byte
	owner  string
	site   workshopSite
}

func (f *adminSiteFixture) access(ctx context.Context, actor string) (workshopAdminAccess, error) {
	return workshopAdminAccess{Admin: actor == f.owner, Setup: f.owner == "" && f.invite != nil}, nil
}
func (f *adminSiteFixture) claim(ctx context.Context, actor string, hash []byte) (bool, error) {
	if f.owner != "" || !bytes.Equal(hash, f.invite) {
		return false, nil
	}
	f.owner = actor
	f.invite = nil
	return true, nil
}
func (f *adminSiteFixture) revisions(ctx context.Context, limit int) ([]workshopSite, error) {
	return []workshopSite{f.site}, nil
}
func (f *adminSiteFixture) publish(ctx context.Context, actor string, site workshopSite) (bool, error) {
	if f.owner != actor || f.site.Version != site.Version {
		return false, nil
	}
	site.Version++
	f.site = site
	return true, nil
}

func TestWorkshopAdminAccessAndPublishing(t *testing.T) {
	const base = "https://cars.example"
	code, hash, err := newCustomerSessionToken()
	if err != nil {
		t.Fatal(err)
	}
	fixture := &adminSiteFixture{invite: hash}
	now := time.Now()
	authStore := &customerSessionFixture{session: customerSession{AccountID: "customer", UID: "test-user", ProjectID: "project", AuthTime: now.Unix(), ExpiresAt: now.Add(time.Hour)}}
	service := &customerAuthService{
		config: customerAuthConfig{Mode: "firebase", ProjectID: "project", Origin: base},
		store:  authStore, verifier: &customerVerifierFixture{}, admin: fixture,
	}
	server := NewServer(staticReadiness{})
	server.customerAuth = service
	handler := server.Handler()
	token, _, err := newCustomerSessionToken()
	if err != nil {
		t.Fatal(err)
	}
	cookie := customerSessionCookie(token, now.Add(time.Hour), now)
	csrf := customerCSRF(token)
	request := func(section, body, origin, header string, login bool, want int) *httptest.ResponseRecorder {
		t.Helper()
		method := "GET"
		if body != "" {
			method = "POST"
		}
		r := httptest.NewRequest(method, base+adminBase+"/api/"+section, strings.NewReader(body))
		if login {
			r.AddCookie(cookie)
		}
		r.Header.Set("Origin", origin)
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("X-CSRF-Token", header)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		if w.Code != want || w.Header().Get("Cache-Control") != "private, no-store" {
			t.Fatalf("%s %s got %d, want %d", method, section, w.Code, want)
		}
		return w
	}
	for _, section := range []string{"access", "site", "vehicles", "articles", "jobs", "overview", "reviews", "compare", "figure", "keys"} {
		request(section, "", "", "", false, 401)
		if section != "access" {
			request(section, "", "", "", true, 403)
		}
	}
	for _, action := range []string{"index", "prepare", "site", "reviews", "keys", "revoke-key"} {
		request(action, "{}", base, csrf, true, 403)
	}
	claim := `{"code":"` + code + `"}`
	request("claim", claim, base, "", true, 403)
	request("claim", claim, "https://other.example", csrf, true, 403)
	request("claim", `{"code":"`+strings.Repeat("z", 43)+`"}`, base, csrf, true, 409)
	request("claim", claim, base, csrf, true, 200)
	if fixture.owner != "customer" || fixture.invite != nil {
		t.Fatal("wrong owner or invitation still active")
	}
	request("compare", "", "", "", true, 400)
	request("compare?article=invalid", "", "", "", true, 400)
	request("compare?article=aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee&revision=other", "", "", "", true, 400)
	request("figure", "", "", "", true, 400)
	request("site", "", "", "", true, 200)
	request("keys", "{}", base, "", true, 403)
	request("revoke-key", "{}", "https://other.example", csrf, true, 403)
	request("site", `{"version":0,"heading":"A","description":"B","extra":true}`, base, csrf, true, 400)
	request("site", `{"version":0,"heading":"A","description":"B"}{}`, base, csrf, true, 400)
	request("site", `{"version":0,"heading":" ","description":"B"}`, base, csrf, true, 400)
	update := `{"version":0,"heading":"A & B","description":"<b>intro</b>","notice":"<script>alert(1)</script>"}`
	request("site", update, base, "invalid", true, 403)
	request("site", update, base, csrf, true, 200)
	request("site", update, base, csrf, true, 409)
	public := func() *httptest.ResponseRecorder {
		r := httptest.NewRequest("GET", base+"/workshop", nil)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		return w
	}
	w := public()
	for _, part := range []string{"A &amp; B", "&lt;b&gt;intro&lt;/b&gt;", "&lt;script&gt;alert(1)&lt;/script&gt;"} {
		if !strings.Contains(w.Body.String(), part) {
			t.Fatalf("public entry missing %s", part)
		}
	}
	if strings.Contains(w.Body.String(), "<script>alert(1)") {
		t.Fatal("notice was interpreted as HTML")
	}
	request("site", `{"version":1,"heading":"New heading","description":"Description","notice":""}`, base, csrf, true, 200)
	next := public()
	if next.Header().Get("ETag") == w.Header().Get("ETag") || strings.Contains(next.Body.String(), "site-notice") {
		t.Fatal("previous version was retained")
	}
	authStore.session.ProjectID = "different"
	request("site", "", "", "", true, 403)
	authStore.session.ProjectID = "project"
	authStore.session.AccountID = "other"
	request("claim", claim, base, csrf, true, 403)
	request("site", "", "", "", true, 403)
	authStore.revoked = true
	request("access", "", "", "", true, 401)
}

func TestWorkshopAdminShellHasNoImplicitPrivileges(t *testing.T) {
	h := NewServer(staticReadiness{}).Handler()
	for _, path := range []string{"", "/", "/admin.css", "/admin.mjs", "/changes.mjs", "/api/overview"} {
		r := httptest.NewRequest("GET", adminBase+path, nil)
		r.Header.Set("X-Autodata-Roles", "platform_admin")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		want := 200
		if path == "/api/overview" {
			want = 401
		}
		if w.Code != want || w.Header().Get("Cache-Control") != "private, no-store" {
			t.Fatalf("admin %q returned %d", path, w.Code)
		}
	}
}

func TestWorkshopAdminComparisonEscapesArticleContent(t *testing.T) {
	// A source and rewrite can have identical block IDs. They share one page.
	doc := &CatalogDocument{Blocks: []CatalogDocumentBlock{
		{Type: "heading", BlockID: "private", Text: "<script>bad()</script>"},
		{Type: "ordered_list", Items: []any{map[string]any{"text": "Use a 17 mm socket.", "source_locator": "private"}}},
		{Type: "table", Rows: [][]any{{"Torque", "24 N·m"}}},
		{Type: "image", ImageID: "a", Alt: `<img src=x onerror=bad()>`},
	}}
	image := CatalogImage{ImageID: "a", URL: adminFigureURL("article", "source", 0), StorageKey: "private"}
	rendered := renderCatalogBlocks(doc, []CatalogImage{image}, true)
	for _, want := range []string{`data-kind="heading"`, "&lt;script&gt;", "<li>Use a 17 mm socket.</li>", "<td>24 N·m</td>", `src="/workshop/admin/api/figure?`, "&lt;img"} {
		if !strings.Contains(rendered, want) {
			t.Errorf("missing %q", want)
		}
	}
	for _, bad := range []string{"private", "<script", "<img src=x", ` id="`} {
		if strings.Contains(rendered, bad) {
			t.Errorf("unexpected content %q", bad)
		}
	}
}

func TestWorkshopAdminPassageScores(t *testing.T) {
	const base = `{"version":1,"minimum":90,"new_phrases":9,"phrases":10,"formatted":5,"blocks":5`
	for _, extra := range []string{"", `,"passages_below_minimum":[]`} {
		score := readWorkshopQuality([]byte(base+extra+"}"), nil)
		raw, err := json.Marshal(score)
		if score == nil || err != nil || bytes.Contains(raw, []byte(`"passages_below_minimum":[]`)) != (extra != "") {
			t.Fatalf("lost passage check status: %s, %v", raw, err)
		}
	}
	const ordered = base + `,"passages_below_minimum":`
	const locations = `["/blocks/3/text","/blocks/4/items/0","/blocks/1/items/0/text",
		"/blocks/0/rows/0/cells/1/blocks/2/text","/blocks/4/items/1/blocks/0/rows/3/2/blocks/1/items/4"]`
	held := readWorkshopQuality([]byte(ordered+locations+"}"), nil)
	if held == nil || len(held.PassagesBelowMinimum) != 5 || held.FieldsBelowMinimum != nil {
		t.Fatal("overall wording concealed a held passage")
	}
	for _, invalid := range []string{
		`[],"fields_below_minimum":[]`, `["private article text"]`, `["/blocks/0"]`,
		`["/blocks/5/text"]`, `["/blocks/01/text"]`, `["/blocks/1/items/-1"]`,
		`["/blocks/2/rows/0/cells/1/text"]`, `["/blocks/3/items/0/label"]`,
		`["/blocks/3/items/1/blocks/0/text/extra"]`, `["/blocks/0/items/9999999999999999999"]`,
	} {
		if readWorkshopQuality([]byte(ordered+invalid+"}"), nil) != nil {
			t.Fatalf("invalid passage report accepted: %s", invalid)
		}
	}
}

func TestWorkshopRevisionLayoutAndPrivateScores(t *testing.T) {
	doc := &CatalogDocument{Blocks: []CatalogDocumentBlock{
		{Type: "paragraph"}, {Type: "ordered_list"},
	}}
	for _, roles := range [][]string{{"reading"}, {"instruction", "sequence"}, {"reading", "private"}} {
		doc.applyWorkshopLayout(roles)
		if doc.WorkshopLayout != nil {
			t.Fatal("unbound layout applied")
		}
	}
	raw := []byte(`{"version":1,"minimum":90,"revision_id":"private","new_phrases":9,"phrases":10,"formatted":1,"blocks":1,"layout":["summary","sequence"]}`)
	score := readWorkshopQuality(raw, doc)
	if score == nil || score.FieldsBelowMinimum != nil || score.NewPhrases != 9 || len(doc.WorkshopLayout) != 2 || doc.WorkshopLayout[1] != "sequence" {
		t.Fatal("missing published report")
	}
	if held := readWorkshopQuality(raw, nil); held == nil || held.Layout != nil {
		t.Fatal("a held draft must expose only measurements")
	}
	structured := func(fields string) *workshopQuality {
		return readWorkshopQuality([]byte(`{"version":1,"minimum":90,"new_phrases":11,"phrases":12,"formatted":12,"blocks":12,"fields_below_minimum":`+fields+`}`), nil)
	}
	if held := structured(`["service_procedures/0/steps/2/action"]`); held == nil || len(held.FieldsBelowMinimum) != 1 {
		t.Fatal("an overall passing percentage concealed a failed instruction")
	}
	if passed := structured("[]"); passed == nil || passed.FieldsBelowMinimum == nil {
		t.Fatal("missing evidence of independent wording checks")
	}
	if structured(`["private article text"]`) != nil {
		t.Fatal("only schema paths may appear in the admin report")
	}
	supplied := []byte(`{"workshop_layout":["reading"],"blocks":[{"type":"paragraph","text":"Example."}]}`)
	if source := projectCatalogDocument(supplied, catalogArticleLinkProjection{}); source == nil || source.WorkshopLayout != nil {
		t.Fatal("a supplier document supplied its own Workshop layout")
	}
}
