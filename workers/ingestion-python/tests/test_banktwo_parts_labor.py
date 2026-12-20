"""Bound parts and labor facts are readable without a prose rewrite."""

from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion.article_document import validate_ordered_document
from autodata_ingestion.article_lifecycle_types import ArticleKey, SourceArticleContext
from autodata_ingestion.source_article_capture import WORKSHOP_CAPTURE_OPTIONS, capture_source_article
from autodata_ingestion.source_connector_client import SourceConnectorError, SourceEnvelopeV1


_REF = "fixture:parts-and-labor"
_TITLE = "Parts and Labor"
_LOCATOR = ("https://fixture.invalid/v1/content/carids/17/resource?"
            "path=/api/v1/content/carids/17/components/23/itypes/91&sourceQuery=locale%3Den_US")


@pytest.fixture
def sample():
    part = {"name": "Cover", "partnumber": "001234", "price": "43.76", "pricecode": ""}
    labor = {"skill": "B", "note": "Includes: Cover Seal. Does Not Include: Oil Change.",
             "standardtime": "1.20", "warrantytime": "0.0"}
    sides = [{"name": "One side", "labor": labor, "qualifiers": []}]
    operation = {"operation": "Remove & Install", "qualifiers": [
        {"name": "Engine", "qualifiers": [{"name": "Front Cover, R&I", "qualifiers": sides}]},
    ]}
    parts = {"qualifiers": [{"name": "Engine", "qualifiers": [{"name": "Front Cover", "part": [part]}]}]}
    data = {"partsAndLabor": {"parts": parts, "labors": {"operations": [operation]}}}
    car = {"year": "2022", "make": "BMW", "model": "230i Coupe (G42)", "engine": "L4-2.0L Turbo (X)", "id": "17"}
    ancestor = {"title": "Front Cover", "type": "Component", "id": "23", "isPassthrough": False}
    body = {"title": _TITLE, "type": "InformationType", "id": "91", "car": car,
            "_links": {"self": {"href": _LOCATOR}}, "_embedded": {"ancestors": [ancestor], "data": data}}
    return {"body": body, "car": car, "ancestor": ancestor, "data": data, "parts": parts,
            "part": part, "labor": labor, "sides": sides}


def _capture(sample, *, locator=_LOCATOR, descriptor=None, source_ref=_REF, kind="labor"):
    raw = json.dumps(sample["body"]).encode()
    key = ArticleKey("banktwo", uuid4(), uuid4(), "vehicle:fixture", source_ref)
    vehicle = {"make": "Bmw", "model": "230i Coupe G42", "year": 2022, "region": "US", "engine_displacement_l": 2.0}
    article = {"opaque_ref": _REF, "resource_ref": _REF, "labor_resource_ref": _REF,
               "title": _TITLE, "category": _TITLE, "component": "Front Cover", **(descriptor or {})}
    context = SourceArticleContext(key, vehicle, article, uuid4(), uuid4(), ("fixture-evidence",))
    reads = []

    class Fixture:
        provider = "banktwo"

        def read_resource(self, ref, *, timeout):
            reads.append(ref)
            assert reads == [_REF]
            return SourceEnvelopeV1(
                str(uuid4()), self.provider, "fixture", "2026-11-01T15:00:00Z", locator,
                {"sha256": sha256(raw).hexdigest(), "media_type": "application/hal+json", "kind": kind},
                raw_resource=raw,
            )

        def put_object(self, key, payload, media_type):
            assert payload == raw and media_type == "application/hal+json"

    fixture = Fixture()
    capture = capture_source_article(
        context, registry={"banktwo": fixture}, object_store=fixture, **WORKSHOP_CAPTURE_OPTIONS,
    )
    assert reads == [_REF]
    return capture


def test_complete_parts_and_labor_tables_preserve_technical_values(sample):
    capture = _capture(sample)
    assert capture.reference_only and not capture.image_only and not capture.diagram_index_paths
    assert capture.projection_version == "source-projection-v5"
    assert capture.projection_status == "readable" and not capture.source_images and not capture.source_steps
    assert [entry["role"] for entry in capture.resource_manifest] == ["body"]
    assert not validate_ordered_document(capture.source_document, strict=True)
    parts, labor = capture.source_document["blocks"]
    assert parts["type"] == labor["type"] == "table"
    assert parts["label"] == "Engine · Front Cover"
    assert parts["columns"] == ["Part", "Part number"]
    assert parts["rows"] == [["Cover", "001234"]]
    assert labor["label"] == "Engine · Front Cover, R&I · Remove & Install (time units unspecified)"
    assert labor["columns"] == ["Labor", "One side"]
    assert labor["rows"] == [
        ["Standard time", "1.20"],
        ["Warranty time", "0.0"],
        ["Skill level", "B"],
        ["Included", "Cover Seal"],
        ["Excluded", "Oil Change"],
    ]
    assert parts["label"] in capture.source_body and labor["label"] in capture.source_body
    visible = json.dumps(capture.source_document) + capture.source_body
    for private in ("43.76", "price", "currency", "$", "https://", "/api/v1/", _REF):
        assert private not in visible.lower()


def test_labor_columns_keep_times_and_scope_with_the_correct_option(sample):
    sample["sides"].append({
        "name": "Both sides", "qualifiers": [],
        "labor": {"skill": "C", "standardtime": "2.10", "warrantytime": "1.5",
                  "note": "Includes: Both Seals. Does Not Include: Alignment."},
    })
    _, labor = _capture(sample).source_document["blocks"]
    assert labor["columns"] == ["Labor", "One side", "Both sides"]
    assert [row[2] for row in labor["rows"]] == ["2.10", "1.5", "C", "Both Seals", "Alignment"]


@pytest.mark.parametrize("options", [
    {"kind": "article"},
    {"source_ref": "different"},
    {"descriptor": {"labor_resource_ref": "different"}},
    {"descriptor": {"opaque_ref": "different"}},
    {"descriptor": {"asset_resource_refs": ["extra"]}},
    {"descriptor": {"category": "Repair"}},
    {"descriptor": {"component": "Rear Cover"}},
    {"locator": _LOCATOR.replace("carids/17", "carids/18", 1)},
    {"locator": _LOCATOR.replace("components/23", "components/24")},
    {"locator": _LOCATOR.replace("itypes/91", "itypes/92")},
    {"locator": _LOCATOR + "&path=/api/v1/content/carids/17/components/23/itypes/91"},
    {"locator": _LOCATOR + "&sourceQuery=locale%3Den_US"},
])
def test_ambiguous_or_mismatched_resource_is_rejected(sample, options):
    with pytest.raises(SourceConnectorError) as error:
        _capture(sample, **options)
    assert error.value.code in {"INVALID_ARTICLE_BODY", "WRONG_APPLICABILITY"}


@pytest.mark.parametrize("section,change", [
    ("body", {"title": "Different title"}),
    ("car", {"id": "18"}),
    ("car", {"year": "2021"}),
    ("car", {"model": "230i Coupe (G22)"}),
    ("car", {"engine": "L4-3.0L Turbo (X)"}),
    ("ancestor", {"id": "24"}),
    ("data", {"article": {"content": "<p>Remove the cover.</p>"}}),
    ("data", {"content": "Remove the cover."}),
    ("parts", {"qualifiers": ["unexpected"]}),
    ("part", {"unrecognized": "unexpected"}),
    ("part", {"partnumber": 1234}),
    ("part", {"name": "https://fixture.invalid/part"}),
    ("labor", {"standardtime": "1.20 or more"}),
    ("labor", {"warrantytime": 0.0}),
    ("labor", {"note": "Remove the cover and clean the sealing surface."}),
])
def test_mismatched_vehicle_malformed_rows_and_mixed_prose_are_rejected(sample, section, change):
    sample[section].update(change)
    with pytest.raises(SourceConnectorError) as error:
        _capture(sample)
    assert error.value.code in {"INVALID_ARTICLE_BODY", "WRONG_APPLICABILITY"}


def test_duplicate_labor_option_labels_are_rejected(sample):
    sample["sides"].append(dict(sample["sides"][0]))
    with pytest.raises(SourceConnectorError, match="invalid_article_body"):
        _capture(sample)
