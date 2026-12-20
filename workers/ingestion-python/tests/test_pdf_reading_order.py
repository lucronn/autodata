"""Workshop PDF reading order, immutable originals and figure captions."""

import base64
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from shutil import which

from PIL import Image
import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from autodata_ingestion import source_adapters
from autodata_ingestion.article_lifecycle_types import PDF_READING_LAYOUT
from autodata_ingestion.ocr import OCRTextBlock, build_ocr_candidates
from autodata_ingestion.pdf_ocr import reader_ocr_lines
from autodata_ingestion.procedure_normalize import normalize_procedure_article
from autodata_ingestion.source_adapters import SourceResource, adapt_bound_pdf_embed
from autodata_ingestion.source_article_capture import WORKSHOP_CAPTURE_OPTIONS, capture_source_article
from test_pdf_figure_order import _image
from test_source_article_capture import capture_fixture


requires_layout = pytest.mark.skipif(not which("pdftotext"), reason="requires Poppler layout")


def _create_pdf(draw):
    stream = BytesIO()
    pdf = canvas.Canvas(stream, invariant=True, pagesize=(612, 792))
    draw(pdf)
    pdf.save()
    return stream.getvalue()


def _read(payload):
    resource = SourceResource.from_bytes("fixture:pdf", "fixture", payload, "application/pdf")
    return adapt_bound_pdf_embed(
        resource, keep_pdf_figure_order=True, keep_multiple_pdf_figures=True,
        keep_compact_pdf_figures=True, keep_pdf_reading_order=True,
    )


def _picture(pdf, image, x=182, y=505):
    pdf.saveState()
    path = pdf.beginPath()
    path.moveTo(x, y)
    path.lineTo(x + 200, y)
    path.lineTo(x + 200, y + 150)
    path.lineTo(x, y + 150)
    path.close()
    pdf.clipPath(path, stroke=0, fill=0)
    pdf.drawImage(image, x, y, width=200, height=150)
    pdf.restoreState()


def _captioned(pdf):
    pdf.drawString(72, 710, "Inspect the seal.")
    _picture(pdf, _image(7))
    pdf.drawCentredString(282, 486, "Figure 4: Seal position")
    pdf.drawString(72, 424, "Install the replacement.")


@requires_layout
@pytest.mark.parametrize("container", ["direct", "linked", "wrapped"])
def test_pdf_caption_and_position_survive_capture_normalization_and_rewrite(capture_fixture, container):
    from autodata_ingestion.procedure_rewrite_auto import render_auto, validate_auto

    data = _create_pdf(_captioned)
    provider = "banktwo" if container == "linked" else "bankone"
    context = capture_fixture.context(provider)
    root = data
    if container == "linked":
        hal = {"_embedded": {"data": {"article": {"content": '<iframe src="/figure"></iframe>'}}}}
        capture_fixture.body(
            provider, json.dumps(hal).encode(), "application/hal+json", assets=["figure"],
            asset_bindings=[{"source_url": "/figure", "resource_ref": "figure"}],
        )
        capture_fixture.body(provider, data, "application/pdf", ref="figure", kind="binary")
    elif container == "wrapped":
        root = json.dumps({"body": {"pdf": base64.b64encode(data).decode()}}).encode()
        capture_fixture.body(provider, root, "application/json")
    else:
        capture_fixture.body(provider, data, "application/pdf", kind="binary")
    options = dict(registry=capture_fixture.registry, object_store=capture_fixture.objects, **WORKSHOP_CAPTURE_OPTIONS)
    captured = capture_source_article(context, **options)
    digest = sha256(root).hexdigest()
    parent, = [entry for entry in captured.resource_manifest if entry.get("sha256") == digest]
    assert parent["pdf_reading_layout"] == PDF_READING_LAYOUT
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    assert captured.source_body.count("Figure 4: Seal position") == 1
    original = captured.source_document
    blocks = original["blocks"]
    assert [b["type"] for b in blocks] == ["paragraph", "image", "paragraph"]
    assert blocks[1]["caption"] == "Figure 4: Seal position"
    assert "_pdf_consumed" not in repr(original)
    normalized = normalize_procedure_article({
        "title": "Seal inspection", "normalized_document": original, "steps": captured.source_steps,
        "body": captured.source_body,
    }, resource_manifest=captured.resource_manifest)
    assert normalized["normalized_document"] == original

    response = {
        "introduction": "This procedure covers seal inspection and replacement.",
        "replacements": [
            {"block_id": blocks[i]["block_id"], "path": f"/blocks/{i}/text", "action": "rewrite", "text": text, "reason": ""}
            for i, text in [(0, "Check the seal."), (2, "Fit the replacement unit.")]
        ],
    }
    rewritten = render_auto(original, response)
    assert validate_auto(original, rewritten, response=response).passed
    assert [b.get("text") or b["caption"] for b in rewritten["blocks"][1:]] == [
        "Check the seal.", "Figure 4: Seal position", "Fit the replacement unit.",
    ]
    assert rewritten["blocks"][2]["storage_key"] == blocks[1]["storage_key"]

    prior = capture_source_article(context, **{**options, "keep_pdf_reading_order": False})
    guarded = capture_source_article(
        replace(context, legacy_published_pdf_reading_roots=frozenset({digest})), **options,
    )
    assert guarded.source_document == prior.source_document
    assert guarded.source_fingerprint == prior.source_fingerprint


@requires_layout
def test_side_by_side_and_reused_figures_follow_visual_order(capture_fixture):
    def draw(pdf):
        left, right = _image(8), _image(9)
        pdf.drawString(72, 720, "Check both seals.")
        _picture(pdf, right, x=321, y=505.0001)
        _picture(pdf, left, x=72)
        pdf.drawString(72, 460, "Fit the right seal.")
        pdf.showPage()
        pdf.drawString(72, 710, "Fit the left seal.")
        _picture(pdf, left)
        pdf.drawString(72, 460, "Check for leaks.")

    data = _create_pdf(draw)
    capture_fixture.body("bankone", data, "application/pdf", kind="binary")
    result = capture_source_article(
        capture_fixture.context("bankone"), registry=capture_fixture.registry,
        object_store=capture_fixture.objects, **WORKSHOP_CAPTURE_OPTIONS,
    )
    blocks = result.source_document["blocks"]
    assert [b.get("text") or b["type"] for b in blocks] == [
        "Check both seals.", "image", "image", "Fit the right seal.", "Fit the left seal.", "image", "Check for leaks.",
    ]
    assert blocks[1]["storage_key"] == blocks[5]["storage_key"] != blocks[2]["storage_key"]
    assert len([r for r in result.resource_manifest if r["role"] == "embedded_asset"]) == 2


@requires_layout
@pytest.mark.skipif(not which("pdftoppm"), reason="requires Poppler rendering")
def test_graphic_includes_callouts_painted_after_prose(monkeypatch):
    from autodata_ingestion import pdf_figure_order

    def draw(pdf):
        _picture(pdf, ImageReader(Image.new("RGB", (240, 160), "white")))
        pdf.drawString(72, 460, "Inspect the pump.")
        pdf.drawString(72, 440, "Check for leaks.")
        pdf.drawString(255, 580, "1")
        pdf.circle(258, 583, 11)
        pdf.drawString(315, 553, "2")

    data = _create_pdf(draw)
    result = _read(data)
    figure, first, last = result["blocks"]
    assert (first["text"], last["text"]) == ("Inspect the pump.", "Check for leaks.")
    with Image.open(BytesIO(base64.b64decode(figure["url"].split(",", 1)[1]))) as image:
        assert image.size == (600, 450)
        assert image.getextrema()[0][0] < 32
    monkeypatch.setattr(pdf_figure_order, "_render_labelled_crop", lambda *_: None)
    fallback = _read(data)
    assert [b["text"] for b in fallback["blocks"] if "text" in b] == [
        "Inspect the pump.", "Check for leaks.", "1", "2",
    ]


@requires_layout
def test_wrapped_numbered_instruction_stays_with_its_diagram():
    first_line = "1. Check the top of the timing cover and inspect the seal carefully for any"
    continuation = "signs of wear around the edge."
    next_step = "2. Clean both surfaces before assembly."

    def draw(pdf):
        pdf.drawString(72, 720, first_line)
        pdf.drawString(90, 706, continuation)
        _picture(pdf, _image(8))
        pdf.drawString(72, 455, next_step)

    result = _read(_create_pdf(draw))
    assert [b.get("text") or b["kind"] for b in result["blocks"]] == [
        first_line + " " + continuation, "image", next_step,
    ]


@requires_layout
def test_overlap_never_consumes_unrelated_text_or_assigns_a_caption():
    def draw(pdf):
        pdf.drawString(72, 730, "Inspect the pump.")
        _picture(pdf, _image(4))
        pdf.drawString(72, 600, "Do not loosen the bolt.")
        pdf.drawString(211, 486, "Figure 4: Seal position")

    result = _read(_create_pdf(draw))
    assert [b.get("text") for b in result["blocks"]] == [
        "Inspect the pump.", "Do not loosen the bolt.", "Figure 4: Seal position", None,
    ]
    assert "caption" not in result["blocks"][-1]


def test_ocr_joins_nearby_words_only_within_the_same_row_and_page(monkeypatch):
    regions = (
        OCRTextBlock("Check", .99, (5, 10, 31, 12)),
        OCRTextBlock("both", .96, (40, 11, 28, 12)),
        OCRTextBlock("seals.", .95, (72, 10, 31, 13)),
        OCRTextBlock("Inspection", .98, (180, 11, 62, 12)),
        OCRTextBlock("Check", .93, (5, 32, 31, 12)),
        OCRTextBlock("gasket.", .90, (40, 32, 41, 13), 2),
    )
    candidates = build_ocr_candidates("a" * 64, regions)
    expected = ["Check both seals.", "Inspection", "Check", "gasket."]
    assert [line for _, line in reader_ocr_lines(candidates)] == expected
    assert [c.data["text"] for c in candidates] == [r.text for r in regions]

    def draw(pdf):
        for page in (1, 2):
            pdf.line(50, 100, 200, 100)
            pdf.showPage()
        pdf.drawString(72, 710, "Fit the seal.")

    monkeypatch.setattr(source_adapters, "extract_scanned_pdf_text", lambda *_args, **_kwargs: regions)
    result = _read(_create_pdf(draw))
    assert result["pdf_reading_layout"]
    assert [b["text"] for b in result["blocks"]] == expected + ["Fit the seal."]
