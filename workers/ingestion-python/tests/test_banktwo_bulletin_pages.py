"""Capture scanned Banktwo bulletins without presenting the hidden search text as repair steps."""

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json

from PIL import Image
import pytest

from autodata_ingestion.article_document import validate_ordered_document
from autodata_ingestion.banktwo_bulletin_pages import BULLETIN_PAGES_LAYOUT
from autodata_ingestion.source_article_capture import WORKSHOP_CAPTURE_OPTIONS, capture_source_article
from test_source_article_capture import capture_fixture


_SEARCH_TEXT = (
    'Pump service (Revision 10) Inspection records should include the vehicle mileage. '
    'Note: Record the <a href="/results">results</a> of the inspection. '
    'Check for leakage at each hose connection and confirm normal operation. '
    'Page 1 of 2 Installation and final inspection.'
)
_CATEGORY = "Technical Service Bulletins"


def _scan(color, size=(1272, 1646), fmt="JPEG"):
    with BytesIO() as output, Image.new("L", size, color) as page:
        page.save(output, format=fmt)
        return output.getvalue()


def _article(fixture, pages, *, media="application/hal+json", category=_CATEGORY, change=None, extra=False):
    context = fixture.context("banktwo")
    bindings = []
    markup = []
    for index, payload in enumerate(pages):
        ref = f"scan-{index}"
        url = f"/images/{index}.jpg"
        bindings.append({"source_url": url, "resource_ref": ref})
        markup.append(
            '<div style="text-align:center;margin-bottom:25px;page-break-inside:avoid;">'
            f'<img class="thumbnail" src="{url}" style="width:800px;max-width:90% !important;" alt="Page" />'
            '</div>'
        )
        if payload is not None:
            kind = "image/png" if payload.startswith(b"\x89PNG") else "image/jpeg"
            fixture.body("banktwo", payload, kind, ref=ref, kind="asset")
    html = f'<html><body>{"".join(markup)}<div style="display:none;">{_SEARCH_TEXT}</div></body></html>'
    if change:
        old, new = change
        assert old in html
        html = html.replace(old, new, 1)
    raw = json.dumps({"_embedded": {"data": {"article": {"content": html}}}}).encode()
    refs = [item["resource_ref"] for item in reversed(bindings)]
    if extra:
        refs.append("orphan")
        fixture.body("banktwo", _scan(210), "image/jpeg", ref="orphan", kind="asset")
    fixture.body("banktwo", raw, media, assets=refs, asset_bindings=bindings[::-1])
    return replace(context, descriptor={**context.descriptor, "category": category}), raw


def _capture(fixture, context, **options):
    return capture_source_article(context, registry=fixture.registry, object_store=fixture.objects, **options)


@pytest.mark.parametrize("count", [1, 2])
def test_captures_only_the_ordered_scans_and_preserves_source_evidence(capture_fixture, count):
    pages = [_scan(255), _scan(230, (2550, 3299))][:count]
    context, raw = _article(capture_fixture, pages)
    previews = []
    captured = _capture(capture_fixture, context, **WORKSHOP_CAPTURE_OPTIONS,
                        on_body_preview=lambda resource, doc: previews.append(doc))
    assert not previews
    assert captured.projection_status == "readable" and captured.image_only
    assert captured.source_body == context.descriptor["title"] and not captured.source_steps
    assert captured.projection_version == "source-projection-v5"
    assert not validate_ordered_document(captured.source_document, strict=True)
    assert captured.source_document["blocks"] == captured.source_images
    assert "Revision" not in json.dumps(captured.source_document)
    assert capture_fixture.objects.data[captured.resources[0]["object_key"]][0] == raw
    for number, (image, page) in enumerate(zip(captured.source_images, pages, strict=True), 1):
        assert image["type"] == "image" and image["status"] == "available"
        assert image["alt"] == image["caption"] == f"Page {number} of {count}"
        assert image["content_sha256"] == sha256(page).hexdigest()
        assert capture_fixture.objects.data[image["storage_key"]] == (page, "image/jpeg")
        assert capture_fixture.resource_calls("banktwo", f"scan-{number - 1}") == 1
    for entries in (captured.resources, captured.resource_provenance, captured.resource_manifest):
        assert entries[0]["banktwo_bulletin_pages"] == BULLETIN_PAGES_LAYOUT
        assert all("banktwo_bulletin_pages" not in entry for entry in entries[1:])

    legacy = _capture(capture_fixture, context, on_body_preview=lambda resource, doc: previews.append(doc))
    assert previews and not legacy.image_only
    assert any(step["number"] == 10 for step in legacy.source_steps)
    assert legacy.evidence_manifest == captured.evidence_manifest
    assert legacy.source_fingerprint != captured.source_fingerprint
    assert legacy.resource_manifest[1:] == captured.resource_manifest[1:]
    assert legacy.resource_manifest[0] == {
        key: value for key, value in captured.resource_manifest[0].items() if key != "banktwo_bulletin_pages"
    }


@pytest.mark.parametrize("options", [
    {"category": "Diagrams"},
    {"media": "application/json"},
    {"change": ("display:none;", "display:block;")},
    {"change": ("display:none;", "display:none;display:block;")},
    {"change": ("<body>", "<body><p>Visible instruction.</p>")},
    {"change": ("</body>", "Visible instruction.</body>")},
    {"change": ("thumbnail", "illustration")},
    {"change": ("page-break-inside:avoid;", "")},
    {"change": ("/images/1.jpg", "/images/0.jpg")},
    {"extra": True},
])
def test_mixed_or_ambiguous_content_keeps_the_legacy_projection(capture_fixture, options):
    context, _ = _article(capture_fixture, [_scan(255), _scan(230)], **options)
    captured = _capture(capture_fixture, context, **WORKSHOP_CAPTURE_OPTIONS)
    legacy = _capture(capture_fixture, context)
    assert not captured.image_only
    assert captured.source_fingerprint == legacy.source_fingerprint
    assert captured.source_document == legacy.source_document
    assert "banktwo_bulletin_pages" not in captured.resource_manifest[0]


@pytest.mark.parametrize("last", [
    pytest.param(None, id="missing"),
    pytest.param(_scan(255), id="duplicate"),
    pytest.param(_scan(230, (612, 792)), id="thumbnail"),
    pytest.param(_scan(230, (1500, 1500)), id="wrong-aspect"),
    pytest.param(_scan(230, fmt="PNG"), id="non-jpeg"),
    pytest.param(_scan(230)[:-500], id="truncated"),
])
def test_incomplete_scans_do_not_remove_text(capture_fixture, last):
    context, _ = _article(capture_fixture, [_scan(255), last])
    captured = _capture(capture_fixture, context, **WORKSHOP_CAPTURE_OPTIONS)
    assert "Revision" in captured.source_body and not captured.image_only
    assert "banktwo_bulletin_pages" not in captured.resource_manifest[0]
