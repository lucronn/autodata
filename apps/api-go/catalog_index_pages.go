package main

import (
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"net/url"
	"regexp"
	"slices"
	"strconv"
)

const catalogIndexPagesPreference = "workshop-index-pages"
const catalogIndexLivePagesPreference = "workshop-index-live-pages"
const catalogIndexPageSize = 100

var catalogIndexOffsetPattern = regexp.MustCompile(`^(0|[1-9][0-9]*00)$`)

type CatalogArticleIndexPage struct {
	Offset   int    `json:"offset"`
	Total    int    `json:"total"`
	Revision string `json:"revision"`
}

type catalogIndexPageRequest struct {
	offset   string
	anchor   string
	category string
}

// Keep the authored descriptor order within each group.
func readableArticlesFirst(items []CatalogArticle) {
	slices.SortStableFunc(items, func(a, b CatalogArticle) int {
		aReady, bReady := a.Availability == "available", b.Availability == "available"
		if aReady == bReady {
			return 0
		}
		if aReady {
			return -1
		}
		return 1
	})
}

func validCatalogCategoryFilter(filters url.Values) bool {
	values, present := filters["category"]
	return !present || len(values) == 1 && len(values[0]) <= 64 && catalogArticleCategoryPattern.MatchString(values[0])
}

func parseCatalogIndexPageRequest(filters url.Values) (catalogIndexPageRequest, bool) {
	if !validCatalogCategoryFilter(filters) {
		return catalogIndexPageRequest{}, false
	}
	page := catalogIndexPageRequest{category: filters.Get("category")}
	offsets, anchors := filters["offset"], filters["anchor"]
	switch len(offsets) + len(anchors) {
	case 0:
		return page, true
	case 1:
		if filters.Has("q") || filters.Has("title") {
			return catalogIndexPageRequest{}, false
		}
		if len(anchors) == 1 {
			page.anchor = anchors[0]
			return page, commerceUUID(page.anchor)
		}
		page.offset = offsets[0]
		return page, catalogIndexOffsetPattern.MatchString(page.offset)
	default:
		return catalogIndexPageRequest{}, false
	}
}

// Hash the current authorized index snapshot in the order used for paging. The projection
// uses only index metadata so retained body bytes and processing timers
// never affect a page revision.
func catalogIndexRevision(items []CatalogArticle) string {
	// Length-prefix each field so separators in article titles are unambiguous.
	// Zero represents an absent value, one represents an empty string.
	sum := sha256.New()
	row := make([]byte, 0, 256)
	field := func(value string) {
		row = binary.AppendUvarint(row, uint64(len(value))+1)
		row = append(row, value...)
	}
	for i := range items {
		item := &items[i]
		row = row[:0]
		field(item.ID)
		field(item.Title)
		field(item.Kind)
		field(item.Component)
		field(item.Category)
		field(item.Availability)
		field(item.ContentStatus)
		field(item.ServiceSchedule)
		for _, value := range []*string{item.SourceRevisionID, item.CanonicalRevisionID, item.ViewRevision, item.ContentOrigin, item.ReviewStatus} {
			if value == nil {
				row = append(row, 0)
			} else {
				field(*value)
			}
		}
		row = strconv.AppendBool(row, item.Complete)
		row = strconv.AppendBool(row, item.SourceBodyPreview)
		sum.Write(row)
	}
	return hex.EncodeToString(sum.Sum(nil))
}

func (requested catalogIndexPageRequest) selectPage(items []CatalogArticle) ([]CatalogArticle, *CatalogArticleIndexPage) {
	total := len(items)
	offset := 0
	if requested.offset != "" {
		requestedOffset, err := strconv.ParseUint(requested.offset, 10, 64)
		if err != nil || requestedOffset >= uint64(total) {
			offset = (total - 1) / catalogIndexPageSize * catalogIndexPageSize
		} else {
			offset = int(requestedOffset)
		}
	} else if requested.anchor != "" {
		for index, item := range items {
			if item.ID == requested.anchor {
				offset = index / catalogIndexPageSize * catalogIndexPageSize
				break
			}
		}
	}
	end := offset + min(catalogIndexPageSize, total-offset)
	return items[offset:end], &CatalogArticleIndexPage{
		Offset: offset, Total: total, Revision: catalogIndexRevision(items),
	}
}
