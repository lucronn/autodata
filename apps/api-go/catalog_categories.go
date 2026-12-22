package main

import (
	"cmp"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode"
)

type CatalogArticleCategory struct {
	ID    string `json:"id"`
	Label string `json:"label"`
	Count int    `json:"count"`
}

var catalogArticleCategoryPattern = regexp.MustCompile(`^[a-z][a-z0-9]*(-[a-z0-9]+)*$`)

// Match only dedicated illustration categories. A generic "Diagrams" bucket
// also includes wiring schematics, and "Parts and Labor" contains price tables.
var workshopPartDiagramCategory = regexp.MustCompile(`(?i)^(?:component location diagrams?|` +
	`(?:shop )?parts? (?:diagrams?|illustrations?|breakdowns?)|` +
	`exploded (?:parts? )?(?:views?|diagrams?))$`)

// The display order is stable across vehicles, search results and pages.
var catalogArticleCategories = []struct {
	id, label, keywords string
}{
	{"maintenance", "Maintenance", "maintenance interval intervals lubrication tuneup"},
	{"brakes", "Brakes", "brake brakes braking abs antilock caliper calipers rotor rotors ebcm"},
	{"engine", "Engine", "engine engines piston pistons cylinder crankshaft camshaft camshafts timing valvetrain ignition turbocharger supercharger spark oil"},
	{"cooling", "Cooling system", "coolant cooling radiator thermostat antifreeze overheating"},
	{"fuel-emissions", "Fuel & emissions", "fuel injector injectors emissions emission exhaust muffler catalytic evaporative evap egr pcv oxygen throttle"},
	{"transmission", "Transmission & drivetrain", "transmission transaxle drivetrain driveline atf cvt clutch differential axle axles driveshaft propeller gearbox shifter 4wd awd"},
	{"steering-suspension", "Steering & suspension", "steering suspension strut struts shock shocks alignment stabilizer knuckle"},
	{"wheels-tires", "Wheels & tires", "wheel wheels tire tires tyre tyres tpms rim rims"},
	{"electrical", "Electrical & lighting", "electrical battery batteries charging alternator starter lighting light lights lamp lamps headlamp headlamps headlight headlights taillamp taillamps fuse fuses wiring relay relays circuit circuits horn radio audio infotainment"},
	{"hvac", "Heating & A/C", "hvac ac heater heating refrigerant evaporator condenser blower defroster ventilation"},
	{"body", "Body & interior", "body interior exterior door doors lock locks window windows windshield windscreen wiper wipers washer mirror mirrors glass hood trunk tailgate liftgate bumper fender seat seats upholstery trim roof sunroof console dashboard"},
	{"safety", "Safety & restraints", "safety restraints restraint airbag airbags srs sir seatbelt seatbelts pretensioner"},
	{"diagnostics", "Diagnostics", "diagnostic diagnostics diagnosis diagnose troubleshooting symptom symptoms dtc dtcs obd obd2 scanner"},
	{"general", "General information", ""},
}

// Build the lookup once. A vehicle can have thousands of descriptors.
var catalogCategoryKeywords = func() map[string]string {
	keywords := make(map[string]string)
	for _, category := range catalogArticleCategories {
		for _, keyword := range strings.Fields(category.keywords) {
			keywords[keyword] = category.id
		}
	}
	return keywords
}()

func catalogCategoryForText(text string) string {
	text = strings.ToLower(text)
	// Resolve compound names before individual words such as "engine" or "seat".
	switch {
	case strings.Contains(text, "oil change"), strings.Contains(text, "tune-up"), strings.Contains(text, "service schedule"):
		return "maintenance"
	case strings.Contains(text, "air bag"), strings.Contains(text, "seat belt"):
		return "safety"
	case strings.Contains(text, "water pump"), strings.Contains(text, "engine cooling"), strings.Contains(text, "engine coolant"):
		return "cooling"
	case strings.Contains(text, "transfer case"), strings.Contains(text, "drive shaft"), strings.Contains(text, "a/t"), strings.Contains(text, "m/t"):
		return "transmission"
	case strings.Contains(text, "steering wheel"), strings.Contains(text, "tie rod"), strings.Contains(text, "control arm"), strings.Contains(text, "ball joint"):
		return "steering-suspension"
	case strings.Contains(text, "a/c"), strings.Contains(text, "air conditioning"), strings.Contains(text, "climate control"):
		return "hvac"
	case strings.Contains(text, "wheel speed sensor"):
		return "brakes"
	case strings.Contains(text, "check engine light"), strings.Contains(text, "trouble code"):
		return "diagnostics"
	}
	for word := range strings.FieldsFuncSeq(text, func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsDigit(r)
	}) {
		if id := catalogCategoryKeywords[word]; id != "" {
			return id
		}
	}
	return ""
}

func catalogArticleCategory(article *CatalogArticle) string {
	if article.ServiceSchedule != "" {
		return "maintenance"
	}
	for _, text := range [...]string{article.Title, article.Component, article.Kind} {
		if id := catalogCategoryForText(text); id != "" {
			return id
		}
	}
	return "general"
}

var serviceMileageTitle = regexp.MustCompile(`(?i)^([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+) miles?(?: or [0-9,]+ kilometers?)?$`)

// Suppliers order 101250 before 11250. Sort just the mileage slots before
// pagination, preserving other procedures and ties such as normal/severe.
func orderServiceIntervals(items []CatalogArticle) {
	type interval struct {
		miles   int
		article CatalogArticle
	}
	var slots []int
	var intervals []interval
	for i, item := range items {
		if item.Category != "maintenance" {
			continue
		}
		match := serviceMileageTitle.FindStringSubmatch(item.Title)
		if match == nil {
			continue
		}
		miles, err := strconv.Atoi(strings.ReplaceAll(match[1], ",", ""))
		if err != nil {
			continue
		}
		slots = append(slots, i)
		intervals = append(intervals, interval{miles, item})
	}
	slices.SortStableFunc(intervals, func(a, b interval) int { return cmp.Compare(a.miles, b.miles) })
	for i, slot := range slots {
		items[slot] = intervals[i].article
	}
}

// Count the entire authorized search result before narrowing it to one category
// and page. Legacy demo lists also contain entries that cannot be opened.
func categorizeCatalogArticles(items []CatalogArticle, selected string, openDemo bool) ([]CatalogArticle, []CatalogArticleCategory) {
	counts := make(map[string]int, len(catalogArticleCategories))
	for i := range items {
		item := &items[i]
		item.Category = catalogArticleCategory(item)
		if !openDemo || item.Availability == "available" {
			counts[item.Category]++
		}
	}
	if selected != "" {
		items = slices.DeleteFunc(items, func(item CatalogArticle) bool {
			return item.Category != selected || openDemo && item.Availability != "available"
		})
	}
	orderServiceIntervals(items)
	categories := make([]CatalogArticleCategory, 0, len(counts))
	for _, category := range catalogArticleCategories {
		if count := counts[category.id]; count > 0 {
			categories = append(categories, CatalogArticleCategory{ID: category.id, Label: category.label, Count: count})
		}
	}
	return items, categories
}
