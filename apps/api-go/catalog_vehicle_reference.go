package main

// CatalogVehicleReference describes a vehicle using manufacturer and regulator
// records. It carries no configuration ID or repair-data applicability.
type CatalogVehicleReference struct {
	Powertrain       string `json:"powertrain"`
	PowertrainSource string `json:"powertrain_source"`
	MarketSource     string `json:"market_source"`
}

type catalogVehicleReferenceKey struct {
	year                int
	region, make, model string
}

var catalogVehicleReferences = map[catalogVehicleReferenceKey]*CatalogVehicleReference{
	// GM identifies the Bolt EV-Inc as the light cargo variant in its US
	// production data. vPIC lists the same model year and electric rear-seat-delete variant.
	{2019, "US", "chevrolet", "bolt-ev-lcv"}: {
		Powertrain:       "Electric",
		PowertrainSource: "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/1GBJF1G0*K4?format=json&modelyear=2019",
		MarketSource:     "https://static.nhtsa.gov/odi/inv/2020/INRL-PE20016-83414P.pdf#page=2",
	},
}

func catalogMakeHasVehicleReference(year int, region, makeSlug string) bool {
	for key := range catalogVehicleReferences {
		if key.year == year && key.region == region && key.make == makeSlug {
			return true
		}
	}
	return false
}
