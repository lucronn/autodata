"""Recover interleaved first-page fields without changing older Workshop PDF projections."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from io import BytesIO

import pytest
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from autodata_ingestion.article_lifecycle_types import PDF_BULLETIN_PANEL_LAYOUT, PDF_READING_LAYOUT
from autodata_ingestion.pdf_bulletin_panel import native_pdf_bulletin_panel
from autodata_ingestion.pdf_figure_order import native_pdf_layout, normalized_native_pdf_text
from autodata_ingestion.procedure_normalize import normalize_procedure_article
from autodata_ingestion.source_article_capture import capture_source_article
from test_pdf_reading_order import _create_pdf, _image, _provide_pdf, _read, requires_layout
from test_source_article_capture import capture_fixture


_HEADER = [
    "BULLETIN NUMBER: AA25-M-001B", "ISSUE DATE: AUGUST 2025", "GROUP: ELECTRICAL",
    "IMPORTANT SERVICE INFORMATION FOR: ✓ SERVICE MANAGER ✓ PARTS MANAGER ✓ WARRANTY ADMINISTRATOR "
    "✓ DEALER PRINCIPAL ✓ TECHNICIAN",
]


@pytest.fixture(scope="module")
def bulletin_font():
    # Give two visible glyphs explicit private-use ToUnicode mappings in a fixture-only font.
    font = TTFont("BulletinFixture", "Vera.ttf")
    font.face.name = b"BulletinFixture"
    for code in (0xF0FC, 0xF0B7):
        font.face.charToGlyph[code] = font.face.charToGlyph[ord("V")]
        font.face.charWidths[code] = font.face.charWidths[ord("V")]
    pdfmetrics.registerFont(font)


def _draw(pdf, *, image_at=735):
    pdf.drawImage(_image(7), 210, image_at, width=180, height=48)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawCentredString(306, 600, "SYNTHETIC WARRANTY BULLETIN")
    pdf.drawCentredString(306, 583, "ENGINE PUMP CONNECTOR COVER")
    pdf.setFont("BulletinFixture", 10)
    for i, text in enumerate(["First vehicle class", "Second vehicle class", "Third vehicle class"]):
        pdf.drawString(155, 531 - i * 15, "\uf0b7 " + text)
    pdf.setFont("Helvetica", 12)
    pdf.drawString(72, 480, "Check whether the vehicle belongs to the listed group.")
    pdf.drawString(72, 225, "Note: Review the coverage period.")
    pdf.drawString(72, 160, "Verify that the power is off.")
    pdf.drawString(72, 75, "Use an approved replacement cover if the inspection reveals corrosion in the marked area.")
    pdf.drawString(72, 61, "When fitting a new seal to the housing on the connector, always inspect the bore with a")
    # Paint both columns and the centered section headings after the first page body.
    pdf.setFont("BulletinFixture", 8)
    for i, text in enumerate(["BULLETIN NUMBER:", "AA25-M-001B", "ISSUE DATE:", "AUGUST 2025", "GROUP:", "ELECTRICAL"]):
        pdf.drawString(436, 710 - i * 14, text)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawCentredString(306, 554, "AFFECTED VEHICLES")
    pdf.drawCentredString(306, 186, "INFORMATION")
    pdf.setFont("BulletinFixture", 7)
    for i, text in enumerate(["IMPORTANT SERVICE", "INFORMATION FOR:", "\uf0fc SERVICE MANAGER",
                              "\uf0fc PARTS MANAGER", "\uf0fc WARRANTY ADMINISTRATOR",
                              "\uf0fc DEALER PRINCIPAL", "\uf0fc TECHNICIAN"]):
        pdf.drawString(80, 705 - i * 11, text)
    pdf.showPage()
    pdf.setFont("Helvetica", 12)
    pdf.drawString(72, 725, "portable light before inserting the replacement connector into the socket and refitting")
    pdf.drawString(72, 711, "the cover.")
    pdf.drawString(72, 680, "Connect the pump.")


@pytest.fixture(scope="module")
def bulletin(bulletin_font):
    return _create_pdf(_draw)


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_bulletin_preserves_the_original_and_replays_the_recorded_layout(capture_fixture, bulletin, container):
    context, root, options = _provide_pdf(capture_fixture, container, bulletin)
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_print_margin_roots=frozenset({digest}))
    legacy = capture_source_article(pinned, **options)
    assert "\uf0fc" in legacy.source_body and "\uf0b7" in legacy.source_body
    assert "with a portable light" not in legacy.source_body
    assert all("pdf_print_margin_layout" not in item for item in legacy.resource_manifest)

    current = capture_source_article(context, **options)
    parent, = [item for item in current.resource_manifest if item.get("sha256") == digest]
    assert parent["pdf_print_margin_layout"] == PDF_BULLETIN_PANEL_LAYOUT
    assert parent["pdf_reading_layout"] == PDF_READING_LAYOUT
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    blocks = current.source_document["blocks"]
    assert blocks[0]["type"] == "image" and len(current.source_images) == 1
    assert [row["text"] for row in blocks if row.get("protected_text")] == _HEADER
    assert [block["text"] for block in blocks[5:13]] == [
        "SYNTHETIC WARRANTY BULLETIN", "ENGINE PUMP CONNECTOR COVER", "AFFECTED VEHICLES",
        "• First vehicle class", "• Second vehicle class", "• Third vehicle class",
        "Check whether the vehicle belongs to the listed group.", "Review the coverage period.",
    ]
    assert blocks[13]["type"] == "heading" and blocks[13]["text"] == "INFORMATION"
    assert blocks[14]["text"] == "Verify that the power is off."
    assert blocks[15]["text"].endswith(
        "inspect the bore with a portable light before inserting the replacement connector into the socket and refitting "
        "the cover."
    )
    assert blocks[16]["text"] == "Connect the pump."
    assert current.source_body.count("BULLETIN NUMBER:") == 1
    assert "\uf0fc" not in current.source_body and "\uf0b7" not in current.source_body
    normalized = normalize_procedure_article({
        "title": "Coverage", "normalized_document": current.source_document, "steps": current.source_steps,
        "body": current.source_body,
    }, resource_manifest=current.resource_manifest)
    assert normalized["normalized_document"] == current.source_document
    assert current.source_fingerprint != legacy.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint
    assert capture_source_article(pinned, **options).source_fingerprint == legacy.source_fingerprint


@requires_layout
def test_native_preview_uses_the_same_panel_and_continuation(bulletin):
    previews = []
    result = _read(bulletin, on_native_text=previews.append)
    assert result["pdf_bulletin_panel"]
    preview, = previews
    text = "\n".join(line for _, line in preview)
    assert text.startswith("\n".join(_HEADER))
    assert text.count("with a portable light") == text.count("portable light") == 1
    assert "\uf0fc" not in text and "\uf0b7" not in text
    assert text.index("INFORMATION\n") < text.index("Verify that the power is off.")


@requires_layout
def test_unplaced_or_midbody_image_keeps_native_order(bulletin_font):
    data = _create_pdf(lambda pdf: _draw(pdf, image_at=350))
    assert _read(data) == _read(data, clean_pdf_print_margins=False)


@requires_layout
def test_panel_requires_complete_geometry_metadata_and_the_same_sentence(bulletin):
    pages = [
        (i, normalized_native_pdf_text(page.extract_text()))
        for i, page in enumerate(PdfReader(BytesIO(bulletin)).pages, 1)
    ]
    layouts = native_pdf_layout(bulletin, 2)
    assert native_pdf_bulletin_panel(layouts, pages)
    for bad_pages in ([], pages[:1], [pages[0], (2, "")], [pages[0], (3, pages[1][1])]):
        assert native_pdf_bulletin_panel(layouts, bad_pages) is None
    for before, after in (
        ("AA25-M-001B", "refer to procedure"), ("AUGUST", "WINTER"), ("ISSUE DATE:", "SERVICE DATE:"),
        ("INFORMATION FOR:", "CAUTION:"), ("\uf0fc TECHNICIAN", "TECHNICIAN"), ("with a\n", "with a.\n"),
        ("portable light", "New paragraph"), ("listed group", "other group"),
    ):
        changed = [(i, text.replace(before, after)) for i, text in pages]
        assert changed != pages
        assert native_pdf_bulletin_panel(layouts, changed) is None
    for bad_layouts in ({}, {1: layouts[1]}, {2: layouts[2]}, {1: None, 2: layouts[2]}):
        assert native_pdf_bulletin_panel(bad_layouts, pages) is None
    for page, label, key, value in (
        (1, "AFFECTED", "xMin", "50"), (1, "BULLETIN", "xMin", "35"), (1, "TECHNICIAN", "xMax", "nan"),
        (2, "portable", "xMin", "88"), (2, "portable", "yMin", "not-a-coordinate"),
    ):
        changed = deepcopy(layouts)
        line = next(line for line in changed[page].findall(".//{*}line") if label in "".join(line.itertext()))
        line.set(key, value)
        assert native_pdf_bulletin_panel(changed, pages) is None
