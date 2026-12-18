package main

import (
	"context"
	"errors"
	"net/url"
	"slices"
	"strings"
	"testing"
)

func TestWorkshopAdminListFilters(t *testing.T) {
	// Empty searches must use an empty PostgreSQL array. A NULL operand to
	// ILIKE ALL would silently hide every row on the initial dashboard page.
	args, err := adminListArgs(nil, nil)
	if err != nil || args[0].([]string) == nil || len(args[0].([]string)) != 0 {
		t.Fatalf("empty search = %#v, %v", args, err)
	}
	args, err = adminListArgs(url.Values{
		"q": {"2021  BMW"}, "offset": {"25"}, "status": {"indexed"},
		"provider": {"banktwo"}, "vehicle": {"ABCDEF12-3456-4000-9000-123456789ABC"},
	}, []string{"indexed"})
	if err != nil || !slices.Equal(args[0].([]string), []string{"%2021%", "%BMW%"}) ||
		args[1] != "banktwo" || args[2] != "abcdef12-3456-4000-9000-123456789abc" || args[3] != "indexed" || args[4] != 25 {
		t.Fatalf("filtered search = %#v, %v", args, err)
	}
	args, err = adminListArgs(url.Values{"q": {`10% a_b c\d`}}, nil)
	if err != nil || !slices.Equal(args[0].([]string), []string{`%10\%%`, `%a\_b%`, `%c\\d%`}) {
		t.Fatalf("literal search = %#v, %v", args, err)
	}
}

func TestWorkshopAdminDataRejectsInvalidFiltersBeforeQuery(t *testing.T) {
	server := &Server{}
	for _, test := range []struct{ section, key, value string }{
		{"articles", "status", "failed"},
		{"vehicles", "status", "published"},
		{"jobs", "status", "empty"},
		{"jobs", "provider", "unrecognized"},
		{"vehicles", "vehicle", "2021 BMW"},
		{"articles", "offset", "-1"},
		{"articles", "offset", "twenty"},
		{"articles", "offset", "1000001"},
		{"jobs", "q", "a\x00b"},
		{"articles", "q", strings.Repeat("a", 161)},
	} {
		_, err := server.workshopAdminData(context.Background(), test.section, url.Values{test.key: {test.value}})
		if !errors.Is(err, ErrInvalidRequest) {
			t.Errorf("%s %s = %q: got %v", test.section, test.key, test.value, err)
		}
	}
}

func TestWorkshopAdminDataMissingPostgres(t *testing.T) {
	for _, store := range []CatalogStore{nil, newMemoryCatalogStore(), (*postgresCatalogStore)(nil), &postgresCatalogStore{}} {
		server := &Server{catalog: store}
		for _, section := range []string{"overview", "vehicles", "articles", "jobs"} {
			if _, err := server.workshopAdminData(context.Background(), section, nil); !errors.Is(err, ErrCatalogNotFound) {
				t.Errorf("%s with %T catalog: got %v", section, store, err)
			}
		}
	}
}
