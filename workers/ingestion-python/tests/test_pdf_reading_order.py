"""Workshop PDF reading order, immutable originals and figure captions."""

import base64
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from shutil import which
from unittest.mock import patch

from PIL import Image, ImageDraw
import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from autodata_ingestion import source_adapters
from autodata_ingestion.article_lifecycle_types import (
    PDF_AXIS_WIRING_LAYOUT, PDF_CAPTION_PAIR_LAYOUT, PDF_CAPTION_ROW_LAYOUT, PDF_COMPACT_FIGURE_LAYOUT,
    PDF_FIGURE_MARK_LAYOUT, PDF_GROUPED_WIRE_LAYOUT, PDF_MARKED_LABEL_LAYOUT, PDF_NATIVE_DRAWING_LAYOUT,
    PDF_CONNECTOR_PATH_LAYOUT, PDF_PIN_LABEL_LAYOUT, PDF_ROWWISE_CAPTION_LAYOUT, PDF_WIRING_TERMINAL_LAYOUT,
    PDF_INLINE_FIGURE_LAYOUT, PDF_PAIRED_HOUSING_LAYOUT,
    PDF_PAIRED_DASH_CAPTION_LAYOUT, PDF_PRINT_MARGIN_LAYOUT, PDF_READING_LAYOUT, PDF_SOFT_WRAP_LAYOUT, PDF_WIRING_DRAWING_LAYOUT, PDF_WRAPPED_CAPTION_LAYOUT,
    PDF_CAPTION_INSTRUCTION_LAYOUT, PDF_DASH_CAPTION_LAYOUT, PDF_PAIRED_ACTION_LAYOUT, PDF_SINGLE_CAPTION_LAYOUT,
    PDF_SINGLE_ACTION_LAYOUT,
)
from autodata_ingestion.ocr import OCRTextBlock, build_ocr_candidates
from autodata_ingestion.pdf_ocr import reader_ocr_lines
from autodata_ingestion.procedure_normalize import normalize_procedure_article
from autodata_ingestion.source_adapters import SourceResource, adapt_bound_pdf_embed
from autodata_ingestion.source_article_capture import WORKSHOP_CAPTURE_OPTIONS, capture_source_article
from test_pdf_figure_order import _compact_figure, _image
from test_source_article_capture import capture_fixture


requires_layout = pytest.mark.skipif(not which("pdftotext"), reason="requires Poppler layout")


def _create_pdf(draw):
    stream = BytesIO()
    pdf = canvas.Canvas(stream, invariant=True, pagesize=(612, 792))
    draw(pdf)
    pdf.save()
    return stream.getvalue()


def _read(payload, **options):
    resource = SourceResource.from_bytes("fixture:pdf", "fixture", payload, "application/pdf")
    return adapt_bound_pdf_embed(
        resource, keep_pdf_figure_order=True, keep_multiple_pdf_figures=True,
        keep_compact_pdf_figures=True, keep_pdf_reading_order=True, **options,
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


def _captioned(pdf, caption="Figure 4: Seal position"):
    pdf.drawString(72, 710, "Inspect the seal.")
    _picture(pdf, _image(7))
    pdf.drawCentredString(282, 486, caption)
    pdf.drawString(72, 424, "Install the replacement.")


def _inline_captioned(pdf, caption):
    pdf.drawString(72, 710, "Inspect the seal.")
    pdf.drawInlineImage(_compact_figure(160), 182, 505, width=200, height=150)
    pdf.drawCentredString(282, 486, caption)
    pdf.drawString(72, 424, "Install the replacement.")


def _connector(pdf, *, table=False):
    pdf.setLineWidth(2)
    pdf.rect(165, 490, 280, 150)
    pdf.rect(261, 640, 88, 16)
    if table:
        pdf.line(165, 565, 445, 565)
        pdf.line(305, 490, 305, 640)
    else:
        for row in range(2):
            for col in range(4):
                pdf.circle(201 + col * 68, 530 + row * 70, 17)


def _native_captioned(pdf, caption="Figure 4: Seal position"):
    pdf.drawString(72, 710, "Inspect the seal.")
    _connector(pdf)
    pdf.drawCentredString(305, 472, caption)
    pdf.drawString(72, 410, "Install the replacement.")


requires_rendering = pytest.mark.skipif(not which("pdftoppm"), reason="requires Poppler rendering")


def _provide_pdf(capture_fixture, container, data):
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
    return context, root, options


@requires_layout
@pytest.mark.parametrize("container", ["direct", "linked", "wrapped"])
@pytest.mark.parametrize("artwork", [_captioned, _inline_captioned, pytest.param(_native_captioned, marks=requires_rendering)])
@pytest.mark.parametrize("caption", ["Figure 4: Seal position", "Fig. 4a – Seal position"])
def test_pdf_caption_and_position_survive_capture_normalization_and_rewrite(capture_fixture, container, artwork, caption):
    from autodata_ingestion.procedure_rewrite_auto import render_auto, validate_auto

    data = _create_pdf(lambda pdf: artwork(pdf, caption))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    captured = capture_source_article(context, **options)
    digest = sha256(root).hexdigest()
    parent, = [entry for entry in captured.resource_manifest if entry.get("sha256") == digest]
    assert parent["pdf_reading_layout"] == PDF_READING_LAYOUT
    assert parent.get("pdf_caption_pair_layout") == (PDF_DASH_CAPTION_LAYOUT if "–" in caption else None)
    if artwork is _native_captioned:
        assert parent["pdf_native_drawing_layout"] == PDF_NATIVE_DRAWING_LAYOUT
        assert sum(r["role"] == "embedded_asset" for r in captured.resource_manifest) == 1
        assert capture_source_article(context, **options).source_fingerprint == captured.source_fingerprint
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    assert captured.source_body.count(caption) == 1
    original = captured.source_document
    blocks = original["blocks"]
    assert [b["type"] for b in blocks] == ["paragraph", "image", "paragraph"]
    assert blocks[1]["caption"] == caption
    assert "_pdf_consumed" not in repr(original)
    if artwork is _inline_captioned:
        assert parent["pdf_inline_figure_layout"] == PDF_INLINE_FIGURE_LAYOUT
        assert parent["pdf_compact_figure_layout"] == PDF_COMPACT_FIGURE_LAYOUT
        png, mime = capture_fixture.objects.data[blocks[1]["storage_key"]]
        assert mime == "image/png"
        with Image.open(BytesIO(png)) as image:
            assert image.convert("RGB").tobytes() == _compact_figure(160).tobytes()
        assert capture_source_article(context, **options).source_fingerprint == captured.source_fingerprint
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
        "Check the seal.", caption, "Fit the replacement unit.",
    ]
    assert rewritten["blocks"][2]["storage_key"] == blocks[1]["storage_key"]

    prior = capture_source_article(context, **{**options, "keep_pdf_reading_order": False})
    guarded = capture_source_article(
        replace(context, legacy_published_pdf_reading_roots=frozenset({digest})), **options,
    )
    assert guarded.source_document == prior.source_document
    assert guarded.source_fingerprint == prior.source_fingerprint
    if artwork is _inline_captioned:
        pinned = replace(context, legacy_published_pdf_inline_figure_roots=frozenset({digest}))
        assert not prior.source_images
        assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    if artwork is _native_captioned:
        # A previously published mixed PDF may already use the reading layout
        # without having captured any paths. Keep that exact projection pinned.
        pinned = replace(context, legacy_published_pdf_drawing_roots=frozenset({digest}))
        assert capture_source_article(pinned, **options).source_document == prior.source_document


@pytest.mark.parametrize("case", ["clipped", "overlap", "rotated", "small"])
def test_unproven_inline_diagram_preserves_the_text(case):
    def draw(pdf):
        pdf.drawString(72, 710, "Inspect the seal.")
        pdf.saveState()
        if case == "clipped":
            path = pdf.beginPath()
            path.rect(72, 505, 105, 150)
            pdf.clipPath(path, stroke=0, fill=0)
        if case == "rotated":
            pdf.translate(250, 500)
            pdf.rotate(90)
        pdf.drawInlineImage(_compact_figure(160), 72, 580 if case == "overlap" else 505,
                            width=32 if case == "small" else 200, height=150)
        pdf.restoreState()
        pdf.drawString(72, 424, "Install the replacement.")

    data = _create_pdf(draw)
    result = _read(data)
    assert result == _read(data, keep_inline_pdf_figures=False)
    assert [b["text"] for b in result["blocks"]] == ["Inspect the seal.", "Install the replacement."]


def test_aligned_inline_figure_falls_back_to_native_text_bounds_without_poppler(monkeypatch):
    from autodata_ingestion import pdf_figure_order

    monkeypatch.setattr(pdf_figure_order, "native_pdf_layout", lambda *args: {})

    def draw(pdf):
        pdf.drawString(72, 710, "Inspect the seal.")
        pdf.drawInlineImage(_compact_figure(160), 72, 505, width=200, height=150)
        pdf.drawString(72, 424, "Install the replacement.")

    result = _read(_create_pdf(draw))
    assert result["pdf_inline_figures"]
    assert [b["kind"] for b in result["blocks"]] == ["text", "image", "text"]


@requires_layout
@pytest.mark.parametrize("case", [
    "table", "disconnected", "overlap", "two-captions", "missing-caption", "distant", "renderer-failed",
    "blank-crop", "clipped-crop",
])
def test_unproven_path_art_keeps_the_original_text(monkeypatch, case):
    from autodata_ingestion import pdf_figure_order

    def draw(pdf):
        pdf.drawString(72, 710, "Check the connector orientation in Figure 4.")
        _connector(pdf, table=case == "table")
        if case == "disconnected":
            pdf.line(72, 470, 108, 470)
        if case == "overlap":
            pdf.drawString(240, 566, "Disconnect the battery.")
        if case != "missing-caption":
            pdf.drawCentredString(305, 430 if case == "distant" else 472, "Figure 4: Pump connector face")
        if case == "two-captions":
            pdf.drawCentredString(305, 455, "Figure 5: Socket")
        pdf.drawString(72, 370, "Connect the pump harness.")

    def fail(*_):
        if case == "renderer-failed":
            raise OSError("renderer offline")
        if case not in {"blank-crop", "clipped-crop"}:
            pytest.fail("ambiguous drawing reached the renderer")
        crop = Image.new("RGB", (864, 522), "white")
        if case == "clipped-crop":
            crop.paste((0, 0, 0), (0, 20, 100, 105))
        buffer = BytesIO()
        crop.save(buffer, format="PNG")
        return buffer.getvalue()

    data = _create_pdf(draw)
    monkeypatch.setattr(pdf_figure_order, "_render_labelled_crop", fail)
    resource = SourceResource.from_bytes("fixture:pdf", "fixture", data, "application/pdf")
    legacy = adapt_bound_pdf_embed(
        resource, keep_pdf_figure_order=True, keep_pdf_reading_order=True, keep_native_pdf_drawings=False,
    )
    assert _read(data) == legacy


@requires_layout
@requires_rendering
def test_native_drawing_above_caption_keeps_the_exact_reference_and_renders_a_verified_trace():
    from autodata_ingestion.diagram_render import render_diagram

    def draw(pdf):
        pdf.drawString(72, 710, "Check the connector orientation in Figure 4.")
        _connector(pdf)
        pdf.drawCentredString(305, 472, "Figure 4: Pump connector face")
        pdf.drawString(72, 410, "Connect the pump harness.")

    first, figure, last = _read(_create_pdf(draw))["blocks"]
    assert first["text"] == "Check the connector orientation in Figure 4."
    assert figure["caption"] == "Figure 4: Pump connector face"
    assert last["text"] == "Connect the pump harness."
    raster = base64.b64decode(figure["url"].split(",", 1)[1])
    with Image.open(BytesIO(raster)) as image:
        assert image.size == (864, 522)
        # Sample the housing, the upper tab and each terminal's right edge.
        terminals = [(218 + col * 68, 530 + row * 70) for col in range(4) for row in range(2)]
        for x, y in [(165, 592), (300, 656), *terminals]:
            assert image.getpixel(((x - 161) * 3, (660 - y) * 3)) == (0, 0, 0)
    trace = render_diagram(raster)
    assert trace and (trace.kind, trace.width, trace.height) == ("trace", 864, 522)


def _pump_wiring(pdf, case="connected", *, emit_wire=None, emit_housing=None, caption="Figure 7: Pump harness wiring"):
    emit_wire = emit_wire or pdf.line
    emit_housing = emit_housing or pdf.rect
    pdf.drawString(72, 710, "Check the pump harness routing in Figure 7.")
    pdf.setLineWidth(2)
    emit_housing(108, 490, 96, 150)
    emit_housing(408, 495 if case == "offset" else 490, 96, 150)
    rows = [(610, "red"), (565, "blue"), (520, "black")]
    if case == "single":
        rows = rows[:1]
    for index, (y, color) in enumerate(rows, 1):
        if case in ("labelled", "colored-labels"):
            if case == "colored-labels":
                pdf.setFillColor(color)
            pdf.drawCentredString(140, y - 4, f"A{index}")
            pdf.drawCentredString(471, y - 4, f"B{index}")
        pdf.setStrokeColor(color)
        pdf.circle(183, y, 8)
        if case != "missing-pin" or y != 565:
            pdf.circle(429, y, 8)
        if y == 565:
            if case == "disconnected":
                continue
            if case == "dashed":
                pdf.setDash([3, 4])
            if case == "invisible":
                pdf.setStrokeColor("white")
        if case == "segments":
            wire = pdf.beginPath()
            wire.moveTo(191, y)
            wire.lineTo(306, y)
            wire.lineTo(421, y)
            pdf.drawPath(wire)
            continue
        right = 415 if case == "gap" and y == 565 else 421
        emit_wire(191, y, right, y + 8 if case == "sloped" else y)
    pdf.setStrokeColor("black")
    if case == "extra-art":
        pdf.line(72, 458, 540, 458)
    pdf.drawCentredString(306, 472, caption)
    pdf.drawString(72, 410, "Connect both plugs.")


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_wiring_between_separate_housings_preserves_text_and_conductors(capture_fixture, container):
    from autodata_ingestion.diagram_render import render_diagram

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(_pump_wiring))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_wiring_roots=frozenset({digest}))
    legacy = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    assert current.source_body == legacy.source_body and not legacy.source_images
    assert current.source_body.count("Figure 7: Pump harness wiring") == 1
    parent, = [r for r in current.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_native_drawing_layout"] == PDF_WIRING_DRAWING_LAYOUT
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint
    first, figure, last = current.source_document["blocks"]
    assert first["text"] == "Check the pump harness routing in Figure 7."
    assert figure["type"] == "image" and figure["caption"] == "Figure 7: Pump harness wiring"
    assert last["text"] == "Connect both plugs."
    raster, mime = capture_fixture.objects.data[figure["storage_key"]]
    assert mime == "image/png"
    with Image.open(BytesIO(raster)) as image:
        assert image.size == (1212, 474)
        for y, color in ((610, (255, 0, 0)), (565, (0, 0, 255)), (520, (0, 0, 0))):
            row = (644 - y) * 3
            # Check each pixel from one terminal to the other, even where
            # the conductor crosses the outlines of the housings.
            assert all(image.getpixel((x, row)) == color for x in range(261, 952))
            assert image.getpixel((213, row)) == image.getpixel((999, row)) == color
    trace = render_diagram(raster)
    assert trace and (trace.kind, trace.width, trace.height) == ("trace", 1212, 474)


@requires_layout
@requires_rendering
def test_colored_pin_labels_and_wires_reproduce_every_antialiased_pixel():
    from autodata_ingestion.diagram_render import _trace_matches, render_diagram

    before, figure, after = _read(_create_pdf(lambda pdf: _pump_wiring(pdf, "colored-labels")))["blocks"]
    assert before["text"] == "Check the pump harness routing in Figure 7."
    assert figure["caption"] == "Figure 7: Pump harness wiring"
    assert after["text"] == "Connect both plugs."
    raster = base64.b64decode(figure["url"].split(",", 1)[1])
    trace = render_diagram(raster)
    assert trace and trace.kind == "trace"
    with Image.open(BytesIO(raster)) as image:
        assert trace.svg.count(b"<path ") == len(image.getcolors(1024))
        assert _trace_matches(image, trace.svg)


@requires_layout
@requires_rendering
def test_mixed_pdf_keeps_published_single_frame_drawings_on_v1(capture_fixture):
    def draw(pdf):
        _native_captioned(pdf)
        pdf.showPage()
        _pump_wiring(pdf)

    context, root, options = _provide_pdf(capture_fixture, "direct", _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_wiring_roots=frozenset({digest}))
    before = capture_source_article(pinned, **options)
    after = capture_source_article(context, **options)
    assert before.resource_manifest[0]["pdf_native_drawing_layout"] == PDF_NATIVE_DRAWING_LAYOUT
    assert after.resource_manifest[0]["pdf_native_drawing_layout"] == PDF_WIRING_DRAWING_LAYOUT
    assert before.source_body == after.source_body
    assert before.source_document["blocks"][:3] == after.source_document["blocks"][:3]
    assert [b["type"] for b in before.source_document["blocks"][3:]] == ["paragraph"] * 3
    assert [b["type"] for b in after.source_document["blocks"][3:]] == ["paragraph", "image", "paragraph"]
    assert capture_source_article(pinned, **options).source_fingerprint == before.source_fingerprint


@requires_layout
@pytest.mark.parametrize("case", [
    "single", "offset", "missing-pin", "disconnected", "gap", "sloped", "dashed", "invisible", "extra-art",
])
def test_ambiguous_wiring_keeps_the_caption_as_text(monkeypatch, case):
    def reject(*_):
        pytest.fail("unproven connections reached the renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", reject)
    result = _read(_create_pdf(lambda pdf: _pump_wiring(pdf, case)))
    assert [block["text"] for block in result["blocks"]] == [
        "Check the pump harness routing in Figure 7.", "Figure 7: Pump harness wiring", "Connect both plugs.",
    ]


def _stacked_wiring(pdf, case="connected", *, emit_wire=None, emit_housing=None, caption="Figure 8: Pump supply wiring"):
    emit_wire = emit_wire or pdf.line
    emit_housing = emit_housing or pdf.rect
    pdf.drawString(72, 710, "Check the pump supply wiring in Figure 8.")
    pdf.setLineWidth(2)
    emit_housing(231, 244, 150, 96)
    emit_housing(235 if case == "offset" else 231, 544, 150, 96)
    for index, (x, color) in enumerate(((261, "red"), (306, "blue"), (351, "black")), 1):
        if case == "labelled":
            pdf.drawCentredString(x, 278, f"A{index}")
            pdf.drawCentredString(x, 595, f"B{index}")
        pdf.setStrokeColor(color)
        pdf.circle(x, 319, 8)
        if case != "missing-pin" or x != 306:
            pdf.circle(x, 565, 8)
        if x == 306:
            if case == "disconnected":
                continue
            if case == "dashed":
                pdf.setDash([3, 4])
            if case in {"segments", "new-move", "reversed", "bend"}:
                wire = pdf.beginPath()
                wire.moveTo(x, 557)
                wire.lineTo(x, 432)
                if case == "new-move":
                    wire.moveTo(x, 420)
                elif case == "reversed":
                    wire.lineTo(x, 445)
                elif case == "bend":
                    wire.lineTo(x + 12, 400)
                wire.lineTo(x, 327)
                pdf.drawPath(wire)
                continue
        emit_wire(x, 557, x, 335 if case == "gap" and x == 306 else 327)
    pdf.setStrokeColor("black")
    pdf.drawCentredString(306, 226, caption)
    pdf.drawString(72, 164, "Connect both plugs.")


@requires_layout
@requires_rendering
@pytest.mark.parametrize("draw, number", [(_pump_wiring, 7), (_stacked_wiring, 8)])
@pytest.mark.parametrize("dash", ["-", "–", "—"])
def test_dash_caption_keeps_native_wiring_and_all_six_pin_labels(draw, number, dash):
    caption = f"Figure {number} {dash} Pump harness wiring"
    result = _read(_create_pdf(lambda pdf: draw(pdf, "labelled", caption=caption)))
    expected = _read(_create_pdf(lambda pdf: draw(pdf, "labelled")))
    first, image, last = result["blocks"]
    assert result["pdf_dash_captions"] and result["native_pin_labels"]
    assert first == expected["blocks"][0] and last == expected["blocks"][2]
    assert image["caption"] == caption and image["url"] == expected["blocks"][1]["url"]


@requires_layout
@pytest.mark.parametrize("caption", [
    "Figure 7 – 9", "Fig. 7 - 3.5 Nm", "Figure 7.2 – Seal", "Figure 7-9", "Figure 7-Pump",
    "Figure 7 – Disconnect the pump", "Figure 7 – Warning: hot surface", "Figure 7 – Torque bolts to 12 Nm",
    "Figure 7 – Pump. Remove the cover", "Figure 7 – See Figure 8", "Figure 7 – Pump and Figure 8",
])
def test_dash_caption_preserves_ranges_measurements_and_instructions(caption):
    raster = _read(_create_pdf(lambda pdf: _captioned(pdf, caption)))
    assert not raster["blocks"][1].get("caption") and raster["blocks"][2]["text"] == caption
    wiring = _read(_create_pdf(lambda pdf: _pump_wiring(pdf, "labelled", caption=caption)))
    assert [block["text"] for block in wiring["blocks"][1:-2]] == ["A1", "B1", "A2", "B2", "A3", "B3"]
    assert wiring["blocks"][-2]["text"] == caption


@requires_layout
def test_dash_caption_above_raster_stays_with_the_figure():
    def draw(pdf):
        pdf.drawString(72, 710, "Inspect the seal.")
        pdf.drawCentredString(282, 666, "Fig. 4A — Seal position")
        _picture(pdf, _image(7))
        pdf.drawString(72, 424, "Install the replacement.")

    first, figure, last = _read(_create_pdf(draw))["blocks"]
    assert first["text"] == "Inspect the seal." and last["text"] == "Install the replacement."
    assert figure["caption"] == "Fig. 4A — Seal position"


@requires_layout
@pytest.mark.parametrize("case", ["off-center", "distant", "duplicate", "continuation", "overwide"])
def test_dash_caption_requires_one_isolated_centered_label_near_the_picture(case):
    def draw(pdf):
        pdf.drawString(72, 710, "Inspect the seal.")
        _picture(pdf, _image(7))
        caption = "Figure 4 – Seal position"
        if case == "overwide":
            caption += " beneath the water pump housing"
        pdf.drawCentredString(302 if case == "off-center" else 282, 450 if case == "distant" else 486, caption)
        if case == "duplicate":
            pdf.drawCentredString(282, 666, caption)
        if case == "continuation":
            pdf.drawCentredString(282, 472, "near the pump housing")
        pdf.drawString(72, 410, "Install the replacement.")

    result = _read(_create_pdf(draw))
    assert not result.get("pdf_dash_captions")
    assert any(b.get("text", "").startswith("Figure 4 – Seal position") for b in result["blocks"])


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_published_v4_captions_replay_without_dash_labels(capture_fixture, container):
    def draw(pdf):
        _wrapped_captions(pdf, 1)
        pdf.showPage()
        _pump_wiring(pdf, "labelled", caption="Figure 7 — Pump harness wiring")
        pdf.showPage()
        _captioned(pdf, "Figure 4 - Seal position")

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_dash_caption_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_SINGLE_CAPTION_LAYOUT), (current, PDF_DASH_CAPTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert prior.source_document["blocks"][:3] == current.source_document["blocks"][:3]
    assert len(prior.source_images) == 2 and len(current.source_images) == 3
    assert "A1" in prior.source_body and "A1" not in current.source_body
    assert prior.source_document["blocks"][-2]["text"] == "Figure 4 - Seal position"
    assert current.source_document["blocks"][4]["caption"] == "Figure 7 — Pump harness wiring"
    assert current.source_document["blocks"][-2]["caption"] == "Figure 4 - Seal position"
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_stacked_harness_keeps_portrait_orientation_and_terminal_colors(capture_fixture, container):
    from autodata_ingestion.diagram_render import render_diagram

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(_stacked_wiring))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_axis_wiring_roots=frozenset({digest}))
    legacy = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    assert current.source_body == legacy.source_body and not legacy.source_images
    parent, = [r for r in current.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_native_drawing_layout"] == PDF_AXIS_WIRING_LAYOUT
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    first, figure, last = current.source_document["blocks"]
    assert first["text"] == "Check the pump supply wiring in Figure 8."
    assert figure["type"] == "image" and figure["caption"] == "Figure 8: Pump supply wiring"
    assert last["text"] == "Connect both plugs."
    raster, mime = capture_fixture.objects.data[figure["storage_key"]]
    assert mime == "image/png"
    with Image.open(BytesIO(raster)) as image:
        assert image.size == (474, 1212)
        for x, color in ((261, (255, 0, 0)), (306, (0, 0, 255)), (351, (0, 0, 0))):
            column = (x - 227) * 3
            assert all(image.getpixel((column, y)) == color for y in range(261, 952))
            assert image.getpixel((column, 213)) == image.getpixel((column, 999)) == color
    trace = render_diagram(raster)
    assert trace and (trace.kind, trace.width, trace.height) == ("trace", 474, 1212)


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("draw", [_pump_wiring, _stacked_wiring])
def test_labelled_pins_stay_in_the_drawing_across_capture_and_replay(capture_fixture, draw, container):
    from autodata_ingestion.diagram_render import render_diagram

    data = _create_pdf(lambda pdf: draw(pdf, "labelled"))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_pin_label_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    captured = capture_source_article(context, **options)
    parent, = [r for r in captured.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_native_drawing_layout"] == PDF_PIN_LABEL_LAYOUT
    assert not prior.source_images and "A1" in prior.source_body and "B3" in prior.source_body
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == captured.source_fingerprint
    before, figure, after = captured.source_document["blocks"]
    assert before["text"].endswith(figure["caption"].split(":")[0] + ".")
    assert after["text"] == "Connect both plugs."
    raster, mime = capture_fixture.objects.data[figure["storage_key"]]
    assert mime == "image/png"
    # All six identifiers must have visible ink away from the strokes and terminals.
    if draw is _pump_wiring:
        labels = [(x - 104, 644 - y + 4) for x in (140, 471) for y in (610, 565, 520)]
    else:
        labels = [(x - 227, 644 - y) for x in (261, 306, 351) for y in (278, 595)]
    with Image.open(BytesIO(raster)) as image:
        for x, y in labels:
            area = image.crop(((x - 9) * 3, (y - 11) * 3, (x + 9) * 3, (y + 2) * 3))
            assert area.getextrema()[0][0] == 0
    vector = render_diagram(raster)
    assert vector and vector.kind == "trace"


@requires_layout
@requires_rendering
@pytest.mark.parametrize("code", ["A1", "A-01"])
@pytest.mark.parametrize("case", ["late", "instruction", "misaligned", "duplicate", "invisible", "ambiguous"])
def test_labels_painted_after_the_caption_need_a_visible_unique_pin(case, code):
    def draw(pdf):
        _pump_wiring(pdf)
        if case == "invisible":
            pdf.setFillColor("white")
        value = "Unplug first." if case == "instruction" else code
        pdf.drawCentredString(140, 581 if case == "misaligned" else 606, value)
        if case == "duplicate":
            pdf.drawCentredString(162, 606, "A2")
        if case == "ambiguous":
            pdf.drawString(72, 380, value)

    data = _create_pdf(draw)
    result = _read(data)
    if case == "late":
        first, image, last = result["blocks"]
        assert first["text"].endswith("Figure 7.")
        assert image["caption"] == "Figure 7: Pump harness wiring"
        assert last["text"] == "Connect both plugs."
    else:
        legacy = adapt_bound_pdf_embed(
            SourceResource.from_bytes("fixture:pdf", "fixture", data, "application/pdf"),
            keep_pdf_figure_order=True, keep_pdf_reading_order=True, keep_pin_labels=False,
        )
        assert result == legacy


def _narrow_harness(pdf, vertical, spacing, labelled, grouped):
    def point(x, y):
        return (y - 259, x + 136) if vertical else (x, y)

    pdf.drawString(72, 710, "Check the harness.")
    pdf.setLineWidth(2)
    for x in (108, 408):
        size = (150, 96) if vertical else (96, 150)
        pdf.rect(*point(x, 490), *size)
    wires = []
    for number, y in enumerate((535, 535 + spacing), 1):
        if labelled:
            for x, tag in ((140, "A"), (471, "B")):
                center, row = point(x, y)
                pdf.drawCentredString(center, row - 4, f"{tag}{number}")
        for x in (183, 429):
            pdf.circle(*point(x, y), 8)
        wires.append((*point(191, y), *point(421, y)))
    if grouped:
        pdf.lines(wires)
    else:
        for wire in wires:
            pdf.line(*wire)
    pdf.drawCentredString(306, 226 if vertical else 472, "Figure 7: Pump harness wiring")
    pdf.drawString(72, 164 if vertical else 410, "Connect both plugs.")


@requires_layout
@requires_rendering
@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("spacing, labelled", [(45, False), (63, False), (63, True), (70, False)])
def test_two_grouped_wires_use_housing_bounds_and_replay_the_previous_crop(vertical, spacing, labelled):
    def pdf_data(grouped):
        return _create_pdf(lambda pdf: _narrow_harness(pdf, vertical, spacing, labelled, grouped))

    data = pdf_data(True)
    result = _read(data)
    assert result["blocks"] == _read(pdf_data(False))["blocks"]
    assert [block["kind"] for block in result["blocks"]] == ["text", "image", "text"]
    resource = SourceResource.from_bytes("fixture:pdf", "fixture", data, "application/pdf")
    prior = adapt_bound_pdf_embed(
        resource, keep_pdf_figure_order=True, keep_multiple_pdf_figures=True,
        keep_compact_pdf_figures=True, keep_pdf_reading_order=True, keep_grouped_wires=False,
    )
    if spacing == 70:
        # Wide unlabelled groups already met the original single-frame rules.
        assert result == prior
    else:
        assert result["native_grouped_wires"]
        assert bool(result.get("native_pin_labels")) == labelled
        assert all(block["kind"] == "text" for block in prior["blocks"])


def _wire_stroke(pdf, draw, case="grouped"):
    # Export the same visible conductors either individually or in one
    # stroked path. Neither move-to commands nor subpath order join wires.
    wires = []
    draw(pdf, "labelled", emit_wire=lambda *points: wires.append(points))
    pdf.setStrokeColor("white" if case == "invisible" else "#a64b00")
    if case == "separate":
        for wire in wires:
            pdf.line(*wire)
        return
    if case == "dashed":
        pdf.setDash([3, 4])
    if case == "duplicate":
        wires[1] = wires[0]
    if case == "gap":
        x, y, right, bottom = wires[1]
        wires[1:2] = [(x, y, 290, y), (300, y, right, bottom)]
    if case == "slope":
        x, y, right, bottom = wires[1]
        wires[1] = (x, y, right, bottom + 2)
    pdf.lines(list(reversed(wires)))


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("draw", [_pump_wiring, _stacked_wiring])
def test_grouped_wiring_keeps_the_exact_individual_strokes_and_pin_labels(capture_fixture, container, draw):
    from autodata_ingestion.diagram_render import _trace_matches, render_diagram

    reference = _read(_create_pdf(lambda pdf: _wire_stroke(pdf, draw, "separate")))
    data = _create_pdf(lambda pdf: _wire_stroke(pdf, draw))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    digest = sha256(root).hexdigest()
    captured = capture_source_article(context, **options)
    parent, = [entry for entry in captured.resource_manifest if entry.get("sha256") == digest]
    assert parent["pdf_native_drawing_layout"] == PDF_GROUPED_WIRE_LAYOUT
    before, figure, after = captured.source_document["blocks"]
    first, original, last = reference["blocks"]
    assert before["text"] == first["text"] and after["text"] == last["text"]
    assert figure["caption"] == original["caption"] and captured.source_body.count(figure["caption"]) == 1
    raster, _ = capture_fixture.objects.data[figure["storage_key"]]
    assert raster == base64.b64decode(original["url"].split(",", 1)[1])
    trace = render_diagram(raster)
    assert trace and trace.kind == "trace"
    with Image.open(BytesIO(raster)) as image:
        assert _trace_matches(image, trace.svg)
    assert capture_source_article(context, **options).source_fingerprint == captured.source_fingerprint


@requires_layout
@requires_rendering
def test_published_labelled_harness_replays_without_grouped_strokes(capture_fixture):
    def draw(pdf):
        _pump_wiring(pdf, "labelled")
        pdf.showPage()
        _wire_stroke(pdf, _stacked_wiring)

    context, root, options = _provide_pdf(capture_fixture, "linked", _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_grouped_wire_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_PIN_LABEL_LAYOUT), (current, PDF_GROUPED_WIRE_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_native_drawing_layout"] == layout
    assert prior.source_document["blocks"][:3] == current.source_document["blocks"][:3]
    assert len(prior.source_images) == 1 and len(current.source_images) == 2
    assert "A1" in prior.source_body and "A1" not in current.source_body
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint


def _path_harness(pdf, draw, outline="closed", case="labelled"):
    def housing(x, y, width, height):
        right, top = x + width, y + height
        corners = [(right, y), (right, top), (x, top)]
        if outline == "clockwise":
            corners.reverse()
        if outline == "crossed":
            corners[0], corners[1] = corners[1], corners[0]
        if outline == "slanted":
            corners[1] = (right - 3, top)
        commands = [f"{x} {y} m"]
        for index, (u, v) in enumerate(corners):
            op = "m" if outline == "disconnected" and index == 1 else "l"
            commands.append(f"{u} {v} {op}")
        commands.append({
            "open": "S", "stroke-close": "s", "explicit": f"{x} {y} l S",
        }.get(outline, "h S"))
        pdf.addLiteral(" ".join(commands))

    draw(pdf, case, emit_housing=housing)


@requires_layout
@requires_rendering
@pytest.mark.parametrize("draw", [_pump_wiring, _stacked_wiring])
@pytest.mark.parametrize("outline", ["closed", "clockwise", "stroke-close", "explicit"])
def test_connector_outline_keeps_wiring_and_caption(draw, outline):
    for case in ("connected", "labelled"):
        result = _read(_create_pdf(lambda pdf: _path_harness(pdf, draw, outline, case)))
        expected = _read(_create_pdf(lambda pdf: draw(pdf, case)))
        assert result["native_connector_paths"]
        assert [block["kind"] for block in result["blocks"]] == ["text", "image", "text"]
        if outline == "explicit":
            # A final line back to the start can paint a different corner join.
            assert result["blocks"][1]["caption"] == expected["blocks"][1]["caption"]
        else:
            assert result["blocks"] == expected["blocks"]


@requires_layout
@pytest.mark.parametrize("outline", ["open", "crossed", "slanted", "disconnected"])
def test_ambiguous_connector_paths_preserve_pin_text(monkeypatch, outline):
    def reject(*_):
        pytest.fail("ambiguous housing reached the renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", reject)
    result = _read(_create_pdf(lambda pdf: _path_harness(pdf, _pump_wiring, outline)))
    assert [block["text"] for block in result["blocks"][1:-2]] == ["A1", "B1", "A2", "B2", "A3", "B3"]
    assert result["blocks"][-2]["text"] == "Figure 7: Pump harness wiring"


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_published_grouped_wiring_replays_without_connector_paths(capture_fixture, container):
    def draw(pdf):
        _wire_stroke(pdf, _pump_wiring)
        pdf.showPage()
        _path_harness(pdf, _stacked_wiring)

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_connector_path_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_GROUPED_WIRE_LAYOUT), (current, PDF_CONNECTOR_PATH_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_native_drawing_layout"] == layout
    assert prior.source_document["blocks"][:3] == current.source_document["blocks"][:3]
    assert len(prior.source_images) == 1 and len(current.source_images) == 2
    assert "A1" in prior.source_body and "A1" not in current.source_body
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


def _terminal_harness(pdf, draw, *, paint="S", ink="white", hyphens=False, case="labelled"):
    def terminal(x, y, radius):
        path = pdf.beginPath()
        path.circle(x, y, radius)
        pdf.saveState()
        pdf.setFillColor(ink)
        pdf.addLiteral(path.getCode() + " " + paint)
        pdf.restoreState()

    centered = pdf.drawCentredString

    def label(x, y, text):
        if hyphens and len(text) == 2 and text[0] in "AB":
            text = text[0] + "-0" + text[1]
        centered(x, y, text)

    with patch.object(pdf, "circle", terminal), patch.object(pdf, "drawCentredString", label):
        draw(pdf, case)


@requires_layout
@requires_rendering
@pytest.mark.parametrize("draw", [_pump_wiring, _stacked_wiring])
@pytest.mark.parametrize("paint", ["B", "B*", "b", "b*"])
def test_white_filled_terminals_preserve_the_original_harness_and_caption(draw, paint):
    # Lowercase b also closes the path, which changes antialiasing at the join.
    reference = "h S" if paint.startswith("b") else "S"
    expected = _read(_create_pdf(lambda pdf: _terminal_harness(pdf, draw, paint=reference)))
    result = _read(_create_pdf(lambda pdf: _terminal_harness(pdf, draw, paint=paint)))
    assert result["native_wiring_terminals"] and result["native_pin_labels"]
    assert result["blocks"] == expected["blocks"]


@requires_layout
@requires_rendering
@pytest.mark.parametrize("draw, box", [(_pump_wiring, (104, 148, 508, 306)), (_stacked_wiring, (227, 148, 385, 552))])
@pytest.mark.parametrize("paint, hyphens", [("S", True), ("B*", True), ("B*", False)])
def test_terminal_ink_and_hyphenated_labels_survive_exact_tracing(draw, box, paint, hyphens):
    from autodata_ingestion.diagram_render import _trace_matches, render_diagram
    from autodata_ingestion.pdf_figure_order import _render_labelled_crop

    case = "labelled" if hyphens else "connected"
    data = _create_pdf(lambda pdf: _terminal_harness(pdf, draw, paint=paint, ink="black", hyphens=hyphens, case=case))
    result = _read(data)
    assert result["native_wiring_terminals"] and bool(result.get("native_pin_labels")) == hyphens
    before, figure, after = result["blocks"]
    assert before["text"].endswith(figure["caption"].split(":")[0] + ".")
    assert after["text"] == "Connect both plugs."
    png = base64.b64decode(figure["url"].split(",", 1)[1])
    trace = render_diagram(png)
    assert trace and trace.kind == "trace"
    with Image.open(BytesIO(_render_labelled_crop(data, 1, box))) as original:
        assert _trace_matches(original, trace.svg)


@requires_layout
@pytest.mark.parametrize("paint, case", [
    ("B", "gap"), ("b*", "missing-pin"), ("B*", "dashed"), ("b", "invisible"),
    ("B*", "offset"), ("B*", "disconnected"), ("f*", "connected"),
])
def test_unproven_filled_terminal_paths_keep_the_original_text(monkeypatch, paint, case):
    def reject(*_):
        pytest.fail("unproven terminals reached the renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", reject)
    result = _read(_create_pdf(lambda pdf: _terminal_harness(pdf, _pump_wiring, paint=paint, case=case)))
    assert [block["text"] for block in result["blocks"]] == [
        "Check the pump harness routing in Figure 7.", "Figure 7: Pump harness wiring", "Connect both plugs.",
    ]


@requires_layout
@pytest.mark.parametrize("case", ["housing", "wire", "crossed"])
def test_only_closed_terminal_arcs_can_use_fill_and_stroke(monkeypatch, case):
    def reject(*_):
        pytest.fail("an unproven fill reached the renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", reject)

    def draw(pdf):
        def housing(x, y, width, height):
            pdf.rect(x, y, width, height, stroke=1, fill=int(case == "housing"))

        def wire(x, y, right, bottom):
            pdf.addLiteral(f"n {x} {y} m {right} {bottom} l B*")

        def crossed(x, y, r):
            # All cardinal points and bounds are present, but opposite points
            # are joined across the terminal instead of around its perimeter.
            path = pdf.beginPath()
            path.moveTo(x + r, y)
            for u, v in ((x - r, y), (x, y + r), (x, y - r), (x + r, y)):
                path.curveTo(x, y, u, v, u, v)
            pdf.drawPath(path, stroke=1, fill=1)

        if case == "crossed":
            monkeypatch.setattr(pdf, "circle", crossed)
        _pump_wiring(pdf, emit_housing=housing, emit_wire=wire if case == "wire" else None)

    assert all(block["kind"] == "text" for block in _read(_create_pdf(draw))["blocks"])


@requires_layout
@pytest.mark.parametrize("label", ["1-3", "A--2", "A-1234", "A-01V", "AB-01"])
def test_non_pin_hyphenated_text_is_never_consumed(label):
    def draw(pdf):
        _pump_wiring(pdf)
        pdf.drawCentredString(140, 606, label)

    result = _read(_create_pdf(draw))
    assert not result.get("native_pdf_drawings")
    assert result["blocks"][-1]["text"] == label


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_published_v6_replays_without_filled_terminals_or_hyphenated_labels(capture_fixture, container):
    def draw(pdf):
        _path_harness(pdf, _pump_wiring)
        pdf.showPage()
        _terminal_harness(pdf, _stacked_wiring, paint="B*", ink="black")
        pdf.showPage()
        _terminal_harness(pdf, _pump_wiring, hyphens=True)

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_wiring_terminal_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_CONNECTOR_PATH_LAYOUT), (current, PDF_WIRING_TERMINAL_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_native_drawing_layout"] == layout
    assert prior.source_document["blocks"][:3] == current.source_document["blocks"][:3]
    assert len(prior.source_images) == 1 and len(current.source_images) == 3
    for code in ("A1", "B3", "A-01", "B-03"):
        assert code in prior.source_body and code not in current.source_body
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


def _paired_housings(pdf, draw, *, case="labelled", emit_wire=None):
    """Paint the connector rectangles in one stroke before the terminals and wires."""
    housings = []

    def housing(x, y, width, height):
        if housings:
            if case == "offset":
                y += 5
            if case == "overlap":
                x = 190
            if case == "degenerate":
                width = 0
        housings.append((x, y, width, height))
        if len(housings) == 2:
            path = pdf.beginPath()
            for rect in reversed(housings) if case == "reverse" else housings:
                path.rect(*rect)
            if case == "extra":
                path.rect(260, 540, 32, 30)
            pdf.saveState()
            if case == "dashed":
                pdf.setDash([3, 4])
            if case == "invisible":
                pdf.setStrokeColor("white")
            pdf.drawPath(path, stroke=1, fill=int(case == "filled"))
            pdf.restoreState()

    def wire(x, y, u, v):
        (emit_wire or pdf.line)(x, y, u - 5 if case == "gap" else u, v)

    draw(pdf, "connected" if case == "unlabelled" else "labelled", emit_housing=housing, emit_wire=wire)
    if case == "unassigned":
        pdf.drawString(275, 580, "X1")


@requires_layout
@requires_rendering
@pytest.mark.parametrize("draw, box", [(_pump_wiring, (104, 148, 508, 306)), (_stacked_wiring, (227, 148, 385, 552))])
@pytest.mark.parametrize("case", ["labelled", "reverse"])
def test_paired_housings_keep_each_pin_and_trace_the_original_pixels(draw, box, case):
    from autodata_ingestion.diagram_render import _trace_matches, render_diagram
    from autodata_ingestion.pdf_figure_order import _render_labelled_crop

    data = _create_pdf(lambda pdf: _paired_housings(pdf, draw, case=case))
    result = _read(data)
    assert result["native_paired_housings"] and result["native_pin_labels"] and result["native_pdf_wiring"]
    assert result["blocks"] == _read(_create_pdf(lambda pdf: draw(pdf, "labelled")))["blocks"]
    first, figure, last = result["blocks"]
    assert first["text"].endswith(figure["caption"].split(":")[0] + ".")
    assert last["text"] == "Connect both plugs."
    png = base64.b64decode(figure["url"].split(",", 1)[1])
    trace = render_diagram(png)
    assert trace and trace.kind == "trace"
    with Image.open(BytesIO(_render_labelled_crop(data, 1, box))) as original:
        assert _trace_matches(original, trace.svg)


@requires_layout
@requires_rendering
def test_paired_housings_keep_grouped_wire_indices_and_prior_unlabelled_crops():
    def grouped(pdf, case, *, emit_wire):
        _paired_housings(pdf, _pump_wiring, case=case, emit_wire=emit_wire)

    result = _read(_create_pdf(lambda pdf: _wire_stroke(pdf, grouped)))
    assert result["native_paired_housings"]
    assert result["blocks"] == _read(_create_pdf(lambda pdf: _wire_stroke(pdf, _pump_wiring)))["blocks"]
    data = _create_pdf(lambda pdf: _paired_housings(pdf, _pump_wiring, case="unlabelled"))
    unlabelled = _read(data)
    assert unlabelled["native_pdf_drawings"] and not unlabelled.get("native_paired_housings")
    assert unlabelled == _read(data, keep_paired_housings=False)


@requires_layout
@pytest.mark.parametrize("case", ["offset", "overlap", "degenerate", "extra", "dashed", "invisible",
                                  "filled", "gap", "unassigned"])
def test_unproven_paired_housings_preserve_the_original_pin_text(monkeypatch, case):
    def reject(*_):
        pytest.fail("unproven connector rectangles reached the renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", reject)
    data = _create_pdf(lambda pdf: _paired_housings(pdf, _pump_wiring, case=case))
    result = _read(data)
    assert result == _read(data, keep_paired_housings=False)
    assert [row["text"] for row in result["blocks"][1:7]] == ["A1", "B1", "A2", "B2", "A3", "B3"]
    assert result["blocks"][7]["text"] == "Figure 7: Pump harness wiring"


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_published_v7_replays_without_paired_housings(capture_fixture, container):
    def draw(pdf):
        _terminal_harness(pdf, _pump_wiring, paint="B*", hyphens=True)
        pdf.showPage()
        _paired_housings(pdf, _stacked_wiring)

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_paired_housing_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_WIRING_TERMINAL_LAYOUT), (current, PDF_PAIRED_HOUSING_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_native_drawing_layout"] == layout
    assert len(prior.source_images) == 1 and len(current.source_images) == 2
    assert prior.source_document["blocks"][:3] == current.source_document["blocks"][:3]
    assert current.source_document["blocks"][4]["caption"] == "Figure 8: Pump supply wiring"
    assert "A1" in prior.source_body and "A1" not in current.source_body
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
@pytest.mark.parametrize("case", ["gap", "slope", "duplicate", "dashed", "invisible"])
def test_incomplete_grouped_wires_preserve_all_pin_text(monkeypatch, case):
    def reject(*_):
        pytest.fail("invalid grouped wire reached the renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", reject)
    result = _read(_create_pdf(lambda pdf: _wire_stroke(pdf, _pump_wiring, case)))
    assert [b["text"] for b in result["blocks"][1:-2]] == ["A1", "B1", "A2", "B2", "A3", "B3"]


@requires_layout
@requires_rendering
@pytest.mark.parametrize("draw", [_pump_wiring, _stacked_wiring])
def test_unbroken_collinear_wire_uses_the_same_pixels_as_a_single_stroke(draw):
    straight = _read(_create_pdf(draw))
    segmented = _read(_create_pdf(lambda pdf: draw(pdf, "segments")))
    assert segmented["native_axis_wiring"]
    assert segmented["blocks"] == straight["blocks"]


@requires_layout
@pytest.mark.parametrize("case", [
    "offset", "missing-pin", "disconnected", "gap", "new-move", "reversed", "bend", "dashed",
])
def test_ambiguous_stacked_wiring_retains_all_text(monkeypatch, case):
    def reject(*_):
        pytest.fail("unproven vertical connection reached the renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", reject)
    result = _read(_create_pdf(lambda pdf: _stacked_wiring(pdf, case)))
    assert [block["text"] for block in result["blocks"]] == [
        "Check the pump supply wiring in Figure 8.", "Figure 8: Pump supply wiring", "Connect both plugs.",
    ]


@requires_layout
@requires_rendering
def test_mixed_harness_replay_preserves_prior_horizontal_wiring_only(capture_fixture):
    def draw(pdf):
        _pump_wiring(pdf)
        pdf.showPage()
        _stacked_wiring(pdf)

    context, root, options = _provide_pdf(capture_fixture, "linked", _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_axis_wiring_roots=frozenset({digest}))
    before = capture_source_article(pinned, **options)
    after = capture_source_article(context, **options)
    for capture, layout in ((before, PDF_WIRING_DRAWING_LAYOUT), (after, PDF_AXIS_WIRING_LAYOUT)):
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_native_drawing_layout"] == layout
    assert before.source_body == after.source_body
    assert before.source_document["blocks"][:3] == after.source_document["blocks"][:3]
    assert [b["type"] for b in before.source_document["blocks"][3:]] == ["paragraph"] * 3
    assert [b["type"] for b in after.source_document["blocks"][3:]] == ["paragraph", "image", "paragraph"]
    assert capture_source_article(pinned, **options).source_fingerprint == before.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == after.source_fingerprint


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


def _caption_pair(pdf, case="below", *, labels=("Figure 4: First plug", "Fig. 5b: Second plug")):
    if case != "standalone":
        pdf.drawString(72, 720, "Compare the plugs.")
    if case == "reversed-prose":
        pdf.drawString(72, 400, "Inspect the pins.")
    # The PDF paints both the pictures and their captions right to left.
    for seed, x, y in ((9, 320, 505.25), (8, 72, 505)):
        image = _image(seed)
        if case == "inline" or (case == "mixed" and seed == 9):
            pixels = Image.frombytes("RGB", image.getSize(), image.getRGBData())
            pdf.drawInlineImage(pixels, x, y, width=200, height=150)
        else:
            _picture(pdf, image, x=x, y=y)
    baseline = 671 if case == "above" else 486
    if case != "missing":
        right = "Fig. 4: Second plug" if case == "duplicate" else labels[1]
        x = {"straddle": 335, "off-center": 435}.get(case, 420)
        pdf.drawCentredString(x, 445 if case == "far" else baseline, right)
    pdf.drawCentredString(172, baseline, labels[0])
    if case == "extra":
        pdf.drawCentredString(172, 467, "Figure 6: Another plug")
    if case == "overlap":
        pdf.drawString(114, 555, "Do not remove this plug.")
    if case != "standalone":
        pdf.drawString(72, 425, "Fit the replacement.")


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("case", ["above", "below", "inline", "mixed"])
def test_independent_captions_stay_with_their_own_side_by_side_pictures(capture_fixture, container, case):
    data = _create_pdf(lambda pdf: _caption_pair(pdf, case))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    digest = sha256(root).hexdigest()
    current = capture_source_article(context, **options)
    parent, = [r for r in current.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_caption_pair_layout"] == PDF_CAPTION_PAIR_LAYOUT
    assert parent.get("pdf_inline_figure_layout") == (PDF_INLINE_FIGURE_LAYOUT if case in {"inline", "mixed"} else None)
    assert parent["pdf_reading_layout"] == PDF_READING_LAYOUT
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    before, left, right, after = current.source_document["blocks"]
    assert before["text"] == "Compare the plugs."
    assert after["text"] == "Fit the replacement."
    for block, label, seed in [(left, "Figure 4: First plug", 8), (right, "Fig. 5b: Second plug", 9)]:
        assert block["type"] == "image" and block["caption"] == label
        assert current.source_body.count(label) == 1
        raster, mime = capture_fixture.objects.data[block["storage_key"]]
        assert mime == "image/png"
        with Image.open(BytesIO(raster)) as image:
            assert image.convert("RGB").tobytes() == _image(seed).getRGBData()
    assert current.source_body.index(left["caption"]) < current.source_body.index(right["caption"])
    normalized = normalize_procedure_article({
        "title": "Plug inspection", "normalized_document": current.source_document,
        "steps": current.source_steps, "body": current.source_body,
    }, resource_manifest=current.resource_manifest)
    assert normalized["normalized_document"] == current.source_document
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
def test_previously_published_pairs_replay_with_legacy_layout_on_mixed_pages(capture_fixture):
    def draw(pdf):
        _captioned(pdf)
        pdf.showPage()
        _caption_pair(pdf)

    context, root, options = _provide_pdf(capture_fixture, "linked", _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_caption_pair_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    parent, = [r for r in prior.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_reading_layout"] == PDF_READING_LAYOUT and "pdf_caption_pair_layout" not in parent
    assert prior.source_document["blocks"][:3] == current.source_document["blocks"][:3]
    assert [b["type"] for b in prior.source_document["blocks"][3:]] == ["paragraph"] * 4 + ["image"] * 2
    assert [b["type"] for b in current.source_document["blocks"][3:]] == ["paragraph", "image", "image", "paragraph"]
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint


@requires_layout
def test_caption_only_page_retains_both_independent_pictures():
    result = _read(_create_pdf(lambda pdf: _caption_pair(pdf, "standalone")))
    left, right = result["blocks"]
    assert left["caption"] == "Figure 4: First plug"
    assert right["caption"] == "Fig. 5b: Second plug"


@requires_layout
@pytest.mark.parametrize("case", ["missing", "duplicate", "straddle", "far", "extra", "overlap", "reversed-prose"])
def test_ambiguous_adjacent_captions_keep_the_original_projection(case):
    data = _create_pdf(lambda pdf: _caption_pair(pdf, case))
    resource = SourceResource.from_bytes("fixture:pdf", "fixture", data, "application/pdf")
    prior = adapt_bound_pdf_embed(
        resource, keep_pdf_figure_order=True, keep_multiple_pdf_figures=True,
        keep_compact_pdf_figures=True, keep_pdf_reading_order=True, keep_caption_pairs=False,
    )
    assert _read(data) == prior


def _sparse_pair(pdf, case="both", *, labels=("Figure 4: First plug", "Figure 5: Second plug")):
    def diagram(color, size=(200, 150)):
        image = Image.new("RGB", size, "white")
        pen = ImageDraw.Draw(image)
        pen.rectangle((12, 15, 188, 135), outline="black", width=2)
        for y in (48, 95):
            pen.line((22, y, 171, y), fill=color, width=2)
            pen.ellipse((10, y - 6, 22, y + 6), outline="black", width=2)
            pen.ellipse((171, y - 6, 183, y + 6), outline="black", width=2)
        return ImageReader(image)

    pdf.drawString(72, 720, "Check both leads.")
    _picture(pdf, diagram("red", (40, 40)) if case == "too-small" else diagram("red"), x=320)
    _picture(pdf, _image(8) if case == "mixed" else diagram("blue"), x=72)
    if case != "uncaptioned":
        pdf.drawCentredString(420, 486, labels[1])
    if case not in ("uncaptioned", "missing"):
        pdf.drawCentredString(172, 486, labels[0])
    pdf.drawString(72, 425, "Inspect the pins.")


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("case", ["both", "mixed"])
def test_sparse_caption_pairs_require_both_placements_and_replay(capture_fixture, container, case):
    from autodata_ingestion.diagram_render import render_diagram

    data = _create_pdf(lambda pdf: _sparse_pair(pdf, case))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_caption_pair_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    assert len(prior.source_images) == (1 if case == "mixed" else 0)
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint
    parent, = [r for r in current.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_caption_pair_layout"] == PDF_CAPTION_PAIR_LAYOUT
    assert parent["pdf_compact_figure_layout"] == PDF_COMPACT_FIGURE_LAYOUT
    before, left, right, after = current.source_document["blocks"]
    assert before["text"] == "Check both leads." and after["text"] == "Inspect the pins."
    assert left["caption"] == "Figure 4: First plug" and right["caption"] == "Figure 5: Second plug"
    for block, color in [(left, (0, 0, 255)), (right, (255, 0, 0))]:
        raster, _ = capture_fixture.objects.data[block["storage_key"]]
        with Image.open(BytesIO(raster)) as image:
            if case == "mixed" and block is left:
                assert image.convert("RGB").tobytes() == _image(8).getRGBData()
                continue
            assert image.getpixel((100, 48)) == color
        trace = render_diagram(raster)
        assert trace and (trace.kind, trace.width, trace.height) == ("trace", 200, 150)


@requires_layout
@pytest.mark.parametrize("case", ["uncaptioned", "missing", "too-small"])
def test_incomplete_sparse_caption_pair_releases_neither_image(case):
    result = _read(_create_pdf(lambda pdf: _sparse_pair(pdf, case)))
    assert "pdf_caption_pairs" not in result
    assert all(block["kind"] == "text" for block in result["blocks"])


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_paired_dash_captions_keep_compact_and_full_size_pictures_in_order(capture_fixture, container):
    from autodata_ingestion.diagram_render import render_diagram

    sparse = ("Figure 4 – First plug", "Figure 5 - Second plug")
    large = ("Fig. 6: Left socket", "Figure 7b — Right socket")

    def draw(pdf):
        _sparse_pair(pdf, labels=sparse)
        pdf.showPage()
        _caption_pair(pdf, "above", labels=large)

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    current = capture_source_article(context, **options)
    parent, = [r for r in current.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_caption_pair_layout"] == PDF_PAIRED_DASH_CAPTION_LAYOUT
    assert parent["pdf_compact_figure_layout"] == PDF_COMPACT_FIGURE_LAYOUT
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    blocks = current.source_document["blocks"]
    assert [b.get("text") or b["caption"] for b in blocks] == [
        "Check both leads.", *sparse, "Inspect the pins.", "Compare the plugs.", *large, "Fit the replacement.",
    ]
    assert len(current.source_images) == 4
    for index, block in enumerate((blocks[1], blocks[2], blocks[5], blocks[6])):
        assert current.source_body.count(block["caption"]) == 1
        raster, _ = capture_fixture.objects.data[block["storage_key"]]
        with Image.open(BytesIO(raster)) as image:
            if index < 2:
                assert image.getpixel((100, 48)) == ((0, 0, 255) if index == 0 else (255, 0, 0))
                assert render_diagram(raster).kind == "trace"
            else:
                assert image.convert("RGB").tobytes() == _image(index + 6).getRGBData()
    normalized = normalize_procedure_article({
        "title": "Plug inspection", "normalized_document": current.source_document,
        "steps": current.source_steps, "body": current.source_body,
    }, resource_manifest=current.resource_manifest)
    assert normalized["normalized_document"] == current.source_document
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_previous_caption_layout_keeps_rowwise_pairs_without_recovering_dash_pairs(capture_fixture, container):
    def draw(pdf):
        _wrapped_captions(pdf, paint="reverse-tails")
        pdf.showPage()
        _sparse_pair(pdf, labels=("Fig. 4 — Socket", "Fig. 5: Connector"))

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_paired_dash_caption_roots=frozenset({digest}))
    previous = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    assert len(previous.source_images) == 2 and len(current.source_images) == 4
    assert previous.source_document["blocks"][:4] == current.source_document["blocks"][:4]
    assert [b["text"] for b in previous.source_document["blocks"][-4:]] == [
        "Check both leads.", "Fig. 5: Connector", "Fig. 4 — Socket", "Inspect the pins.",
    ]
    for capture, layout in [(previous, PDF_ROWWISE_CAPTION_LAYOUT), (current, PDF_PAIRED_DASH_CAPTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert capture_source_article(pinned, **options).source_fingerprint == previous.source_fingerprint


@requires_layout
@pytest.mark.parametrize("invalid", [
    "Figure 4 – Repeated number", "Fig. 04: Same number", "Fig. 5 - 8", "Figure 5–8", "Figure 5 – 12 Nm",
    "Fig. 5 - Remove the plug", "Figure 5 — Reinstall the plug", "Fig. 5: Danger: high voltage",
    "Figure 5 – Plug. Check the pins", "Fig. 5 — Connector and Fig. 6", "Figure 5.2 – Socket",
])
def test_misleading_dash_pairs_never_release_compact_images(invalid):
    data = _create_pdf(lambda pdf: _sparse_pair(pdf, labels=("Figure 4 – Socket", invalid)))
    result = _read(data)
    assert result == _read(data, keep_paired_dash_captions=False)
    assert all(block["kind"] == "text" for block in result["blocks"])


@requires_layout
@pytest.mark.parametrize("case", ["off-center", "far", "straddle", "overlap", "missing", "extra", "reversed-prose"])
def test_unproven_dash_ownership_preserves_existing_text_and_raster_positions(case):
    data = _create_pdf(lambda pdf: _caption_pair(pdf, case, labels=("Figure 4 – Socket", "Fig. 5: Connector")))
    assert _read(data) == _read(data, keep_paired_dash_captions=False)


def _row_image(number):
    if number % 2 == 0:
        return _image(number)
    image = Image.new("RGB", (200, 150), "white")
    pen = ImageDraw.Draw(image)
    pen.rectangle((8, 8, 191, 141), outline="black", width=2)
    pen.line((20, 75, 175, 75), width=3, fill=(30 * number, 0, 0))
    return ImageReader(image)


def _caption_rows(pdf, columns=3, rows=1, case="below"):
    pdf.drawString(32, 735, "Check the harness.")
    width = 164 if columns == 3 else 210
    for row in range(rows):
        y = 550 - 260 * row
        # The paint order differs from the visual order within each row.
        for column in reversed(range(columns)):
            number = row * columns + column + 1
            x = 36 + column * (width + 24)
            pdf.drawImage(_row_image(number), x, y, width, 132)
            baseline = y + 142 if case == "above" else y - 18
            if number == 3:
                if case == "missing":
                    continue
                if case == "duplicate":
                    number = 1
                if case == "far":
                    baseline -= 32
                if case == "straddle":
                    x -= width / 2
            pdf.drawCentredString(x + width / 2, baseline, f"Figure {number}: Plug")
        if case == "overlap":
            pdf.drawString(72, y + 60, "Do not remove this plug.")
        pdf.drawString(32, y - 70, "Inspect the pins." if row == rows - 1 else "Disconnect the leads.")


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("columns, rows, case", [(3, 1, "below"), (2, 2, "above")])
def test_caption_rows_follow_the_diagrams_and_prose(capture_fixture, container, columns, rows, case):
    data = _create_pdf(lambda pdf: _caption_rows(pdf, columns, rows, case))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    captured = capture_source_article(context, **options)
    digest = sha256(root).hexdigest()
    parent, = [r for r in captured.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_caption_pair_layout"] == PDF_CAPTION_ROW_LAYOUT
    assert parent["pdf_compact_figure_layout"] == PDF_COMPACT_FIGURE_LAYOUT
    blocks = iter(captured.source_document["blocks"])
    assert next(blocks)["text"] == "Check the harness."
    for row in range(rows):
        if row:
            assert next(blocks)["text"] == "Disconnect the leads."
        for column in range(columns):
            number = row * columns + column + 1
            block = next(blocks)
            assert block["caption"] == f"Figure {number}: Plug"
            assert captured.source_body.count(block["caption"]) == 1
            raster, _ = capture_fixture.objects.data[block["storage_key"]]
            with Image.open(BytesIO(raster)) as image:
                assert image.convert("RGB").tobytes() == _row_image(number).getRGBData()
    assert next(blocks)["text"] == "Inspect the pins."
    assert next(blocks, None) is None
    normalized = normalize_procedure_article({
        "title": "Harness inspection", "normalized_document": captured.source_document,
        "steps": captured.source_steps, "body": captured.source_body,
    }, resource_manifest=captured.resource_manifest)
    assert normalized["normalized_document"] == captured.source_document
    assert capture_source_article(context, **options).source_fingerprint == captured.source_fingerprint


@requires_layout
def test_pair_layout_replays_pairs_without_adding_new_rows(capture_fixture):
    def draw(pdf):
        _caption_pair(pdf)
        pdf.showPage()
        _caption_rows(pdf)

    context, root, options = _provide_pdf(capture_fixture, "linked", _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_caption_row_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_CAPTION_PAIR_LAYOUT), (current, PDF_CAPTION_ROW_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert prior.source_document["blocks"][:4] == current.source_document["blocks"][:4]
    assert len(prior.source_images) == 3
    assert len(current.source_images) == 5
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint


@requires_layout
@pytest.mark.parametrize("case", ["missing", "duplicate", "straddle", "far", "overlap"])
def test_ambiguous_caption_rows_preserve_the_previous_projection(case):
    data = _create_pdf(lambda pdf: _caption_rows(pdf, case=case))
    resource = SourceResource.from_bytes("fixture:pdf", "fixture", data, "application/pdf")
    prior = adapt_bound_pdf_embed(
        resource, keep_pdf_figure_order=True, keep_multiple_pdf_figures=True,
        keep_compact_pdf_figures=True, keep_pdf_reading_order=True, keep_caption_rows=False,
    )
    assert _read(data) == prior


def _wrapped_captions(pdf, columns=2, case="below", *, image_start=5, tails=None, paint="columns"):
    deferred = []
    pdf.drawString(32, 735, "Compare the terminals.")
    width = 210 if columns == 2 else 164
    baseline = 668 if case == "above" else 492
    for index in reversed(range(columns)):
        x = 36 + (width + 24) * index
        center = x + width / 2
        pdf.drawImage(_row_image(index + image_start), x, 510, width, 132)
        if case == "off-center":
            center += 8
        label = ["Alternator", "Starter", "Battery"][index]
        head = f"Figure {index + 1}: {label} harness"
        tail = f"connector at pin {index + 1}"
        tail = {
            "warning": "warning: high voltage",
            "instruction": "Disconnect the battery.",
            "action": "disconnect the battery",
            "prohibition": "do not touch the cable",
            "release": "press the release tab",
            "conditional": "if the lamp is on",
            "requirement": "the pin must be clean",
            "torque": "torque bolts to 20 Nm",
            "step": "2. Pull the clip",
            "fluid": "drain the coolant",
            "support": "support the vehicle",
            "protection": "wear gloves",
            "harness": "unplug the harness",
            "wait": "wait for ten seconds",
        }.get(case, tail)
        if tails is not None:
            tail = tails[index]
        if case == "reversed":
            pdf.drawCentredString(center, baseline - 14, tail)
        pdf.drawCentredString(center, baseline, head)
        if case != "reversed":
            line = (center + (10 if case == "offset" else 0), baseline - (30 if case == "far" else 14), tail)
            if paint == "columns":
                pdf.drawCentredString(*line)
            else:
                deferred.append(line)
    if paint == "interrupted":
        pdf.drawString(32, 450, "Check the insulation.")
    for line in reversed(deferred) if paint == "reverse-tails" else deferred:
        pdf.drawCentredString(*line)
    pdf.drawString(32, 420, "Seat the plugs.")


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("columns, case", [(1, "above"), (1, "below"), (2, "above"), (3, "below")])
def test_wrapped_captions_stay_with_their_own_diagrams(capture_fixture, container, columns, case):
    data = _create_pdf(lambda pdf: _wrapped_captions(pdf, columns, case))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    captured = capture_source_article(context, **options)
    digest = sha256(root).hexdigest()
    parent, = [r for r in captured.resource_manifest if r.get("sha256") == digest]
    expected_layout = PDF_SINGLE_CAPTION_LAYOUT if columns == 1 else PDF_WRAPPED_CAPTION_LAYOUT
    assert parent["pdf_caption_pair_layout"] == expected_layout
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    before, *pictures, after = captured.source_document["blocks"]
    assert before["text"] == "Compare the terminals." and after["text"] == "Seat the plugs."
    assert len(pictures) == columns
    for index, picture in enumerate(pictures):
        label = ["Alternator", "Starter", "Battery"][index]
        caption = f"Figure {index + 1}: {label} harness connector at pin {index + 1}"
        assert picture["caption"] == caption and captured.source_body.count(caption) == 1
        raster, _ = capture_fixture.objects.data[picture["storage_key"]]
        with Image.open(BytesIO(raster)) as image:
            assert image.convert("RGB").tobytes() == _row_image(index + 5).getRGBData()
    normalized = normalize_procedure_article({
        "title": "Harness connectors", "normalized_document": captured.source_document,
        "steps": captured.source_steps, "body": captured.source_body,
    }, resource_manifest=captured.resource_manifest)
    assert normalized["normalized_document"] == captured.source_document
    assert capture_source_article(context, **options).source_fingerprint == captured.source_fingerprint


@requires_layout
@requires_rendering
@pytest.mark.parametrize("baseline", [689, 472])
def test_wrapped_caption_retains_the_native_connector_drawing(baseline):
    def draw(pdf):
        pdf.drawString(32, 735, "Inspect the contacts.")
        _connector(pdf)
        pdf.drawCentredString(305, baseline, "Figure 5: Harness side")
        pdf.drawCentredString(305, baseline - 14, "connector face and latch")
        pdf.drawString(32, 400, "Secure the clips.")

    before, figure, after = _read(_create_pdf(draw))["blocks"]
    assert before["text"] == "Inspect the contacts." and after["text"] == "Secure the clips."
    assert figure["caption"] == "Figure 5: Harness side connector face and latch"
    assert figure["url"] == _read(_create_pdf(_native_captioned))["blocks"][1]["url"]


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_published_wrapped_pair_replays_without_joining_single_caption(capture_fixture, container):
    def draw(pdf):
        _wrapped_captions(pdf)
        pdf.showPage()
        _wrapped_captions(pdf, 1, "above", image_start=7)

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_single_caption_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_WRAPPED_CAPTION_LAYOUT), (current, PDF_SINGLE_CAPTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert prior.source_document["blocks"][:4] == current.source_document["blocks"][:4]
    assert len(prior.source_images) == len(current.source_images) == 3
    assert prior.source_document["blocks"][-3]["text"] == "connector at pin 1"
    assert current.source_document["blocks"][-2]["caption"] == "Figure 1: Alternator harness connector at pin 1"
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint


@requires_layout
@pytest.mark.parametrize("case", [
    "warning", "instruction", "action", "prohibition", "release", "conditional", "step",
    "requirement", "torque", "fluid", "support", "protection", "harness", "wait",
    "offset", "off-center", "far", "reversed",
])
def test_single_caption_preserves_adjacent_prose_and_unproven_wraps(case):
    data = _create_pdf(lambda pdf: _wrapped_captions(pdf, 1, case))
    prior = adapt_bound_pdf_embed(
        SourceResource.from_bytes("fixture:pdf", "fixture", data, "application/pdf"),
        keep_pdf_figure_order=True, keep_multiple_pdf_figures=True,
        keep_compact_pdf_figures=True, keep_pdf_reading_order=True, keep_single_captions=False,
    )
    assert _read(data) == prior


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("side", ["above", "below"])
def test_single_figure_commands_stay_in_the_procedure_and_replay(capture_fixture, container, side):
    from autodata_ingestion.procedure_rewrite_full import prose_slots

    def draw(pdf):
        _sparse_pair(pdf, labels=("Fig. 4 — Socket", "Fig. 5: Connector"))
        pdf.showPage()
        _wrapped_captions(pdf, 1, side, tails=["reinstall the battery"])
        pdf.showPage()
        _captioned(pdf, "Figure 6 – Refit the cover")

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    current = capture_source_article(context, **options)
    blocks = current.source_document["blocks"]
    _, first, second, _, _, seal, refit, _ = blocks[4:]
    action, picture = (first, second) if side == "above" else (second, first)
    assert picture["caption"] == "Figure 1: Alternator harness"
    assert action["type"] == "step" and action["text"] == "reinstall the battery"
    assert seal["caption"] == "Figure 6"
    assert refit["type"] == "step" and refit["text"] == "Refit the cover"
    editable = [slot["text"] for slot in prose_slots(current.source_document)]
    assert editable.count(action["text"]) == editable.count(refit["text"]) == 1
    assert current.source_body.count("reinstall the battery") == current.source_body.count("Refit the cover") == 1
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root

    pinned = replace(context, legacy_published_pdf_single_action_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    previous = prior.source_document["blocks"]
    assert previous[:4] == blocks[:4]
    assert previous[5]["caption"] == "Figure 1: Alternator harness reinstall the battery"
    assert previous[8]["caption"] == "Figure 6 – Refit the cover"
    assert previous[5]["storage_key"] == picture["storage_key"]
    assert previous[8]["storage_key"] == seal["storage_key"]
    for capture, layout in [(prior, PDF_PAIRED_DASH_CAPTION_LAYOUT), (current, PDF_SINGLE_ACTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
@pytest.mark.parametrize("caption, label, instruction", [
    ("Figure 4: Refit the cover", "Figure 4", "Refit the cover"),
    ("Fig. 5. Reinstall the harness", "Fig. 5", "Reinstall the harness"),
    ("Figure 4: Remove the cover.", "Figure 4", "Remove the cover."),
    ("Fig. 4a: Disconnect both plugs", "Fig. 4a", "Disconnect both plugs"),
])
def test_printed_figure_keeps_the_number_and_returns_the_command_to_prose(caption, label, instruction):
    data = _create_pdf(lambda pdf: _captioned(pdf, caption))
    before, image, action, after = _read(data)["blocks"]
    assert image["caption"] == label and action == {"kind": "step", "text": instruction}
    original = _read(data, keep_single_actions=False)["blocks"]
    assert original == [before, {**image, "caption": caption}, after]


@requires_layout
@pytest.mark.parametrize("caption", [
    "Figure 4 – Reinstallation position", "Figure 4 – Refit-ready connector", "Fig. 5: Fit and finish",
    "Figure 4: Check valve", "Figure 4: Refit position", "Figure 4: Reinstall instructions",
])
def test_single_figure_commands_preserve_descriptive_labels(caption):
    data = _create_pdf(lambda pdf: _captioned(pdf, caption))
    current = _read(data)
    assert current["blocks"][1]["caption"] == caption
    assert current == _read(data, keep_single_actions=False)


@requires_layout
@requires_rendering
def test_linked_wiring_instruction_is_scored_and_keeps_the_figure_on_its_referencing_step(capture_fixture):
    from autodata_ingestion.universal_validation import checked_extraction, field_wording

    data = _create_pdf(lambda pdf: _pump_wiring(pdf, "labelled", caption="Figure 7: Reinstall the harness"))
    context, _, options = _provide_pdf(capture_fixture, "linked", data)
    source = capture_source_article(context, **options).source_document
    check, drawing, reinstall, connect = source["blocks"]
    metadata = {"title": "Pump harness installation", "kind": "procedure"}
    original = checked_extraction(source, metadata=metadata)
    replacement = {**reinstall, "text": "Fit the wiring harness back in place."}
    draft = {**source, "blocks": [check, drawing, replacement, connect]}
    article = checked_extraction(source, metadata=metadata, candidate=draft)
    steps = article["service_procedures"][0]["steps"]
    assert [step["action"] for step in steps] == [check["text"], replacement["text"], connect["text"]]
    assert steps[0]["media_ref"] == article["media"][0]["ref_id"] == drawing["block_id"]
    path = "service_procedures/0/steps/1/action"
    assert field_wording(original, original)[path] == (0, 1)
    assert field_wording(original, article)[path] == (1, 1)


@requires_layout
@requires_rendering
def test_dash_command_retains_the_numbered_wiring_drawing_and_pin_labels():
    data = _create_pdf(lambda pdf: _pump_wiring(pdf, "labelled", caption="Figure 7 – Reinstall the harness"))
    result = _read(data)
    before, image, action, after = result["blocks"]
    assert result["native_pin_labels"] and image["caption"] == "Figure 7"
    assert action == {"kind": "step", "text": "Reinstall the harness"}
    original = _read(data, keep_single_actions=False)["blocks"]
    assert before == original[0] and after == original[2]
    assert image == {**original[1], "caption": "Figure 7"}


@requires_layout
@pytest.mark.parametrize("columns", [2, 3])
@pytest.mark.parametrize("case", [
    "release", "conditional", "requirement", "torque", "fluid", "support", "protection", "harness", "wait",
])
def test_paired_captions_keep_repeated_service_instructions_as_text(columns, case):
    result = _read(_create_pdf(lambda pdf: _wrapped_captions(pdf, columns, case)))
    single = _read(_create_pdf(lambda pdf: _wrapped_captions(pdf, 1, case)))
    assert result["pdf_caption_instructions"]
    before, *items, after = result["blocks"]
    assert before["text"] == "Compare the terminals." and after["text"] == "Seat the plugs."
    assert len(items) == columns * 2
    for index, label in enumerate(("Alternator", "Starter", "Battery")[:columns]):
        picture, instruction = items[index * 2:index * 2 + 2]
        assert picture["kind"] == "image" and picture["caption"] == f"Figure {index + 1}: {label} harness"
        assert instruction == single["blocks"][2] and instruction["kind"] == "text"


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("side", ["above", "below"])
def test_paired_caption_instructions_preserve_columns_and_replay(capture_fixture, container, side):
    tails = ["torque bolts to 20 Nm", "connector at pin 2", "wear gloves"]

    def draw(pdf):
        _wrapped_captions(pdf, 3, side, tails=tails)
        pdf.showPage()
        _captioned(pdf, "Figure 4 - Seal position")

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_caption_instruction_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_DASH_CAPTION_LAYOUT), (current, PDF_CAPTION_INSTRUCTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
        assert len(capture.source_images) == 4
    old = prior.source_document["blocks"]
    new = current.source_document["blocks"]
    assert "_pdf_instruction" not in repr(new)
    assert len(new) == len(old) + 2
    assert [b["storage_key"] for b in new if b["type"] == "image"] == [
        b["storage_key"] for b in old if b["type"] == "image"
    ]
    assert new[3]["caption"] == old[2]["caption"] == "Figure 2: Starter harness connector at pin 2"
    assert new[-2]["caption"] == old[-2]["caption"] == "Figure 4 - Seal position"
    for start, previous, tail in [(1, old[1], tails[0]), (4, old[3], tails[2])]:
        first, second = new[start:start + 2]
        text, picture = (first, second) if side == "above" else (second, first)
        assert text["type"] == "paragraph" and text["text"] == tail
        assert previous["caption"] == picture["caption"] + " " + tail
        assert current.source_body.count(tail) == 1
    normalized = normalize_procedure_article({
        "title": "Harness connectors", "normalized_document": current.source_document,
        "steps": current.source_steps, "body": current.source_body,
    }, resource_manifest=current.resource_manifest)
    assert normalized["normalized_document"] == current.source_document
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
def test_published_caption_rows_replay_without_joining_wraps(capture_fixture):
    def draw(pdf):
        _caption_rows(pdf)
        pdf.showPage()
        _wrapped_captions(pdf)

    context, root, options = _provide_pdf(capture_fixture, "linked", _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_wrapped_caption_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for capture, layout in [(prior, PDF_CAPTION_ROW_LAYOUT), (current, PDF_WRAPPED_CAPTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert prior.source_document["blocks"][:5] == current.source_document["blocks"][:5]
    assert len(prior.source_images) == 4 and len(current.source_images) == 5
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint


@requires_layout
@pytest.mark.parametrize("case", ["warning", "instruction", "action", "prohibition"])
def test_repeated_actions_stay_beside_their_paired_pictures(case):
    data = _create_pdf(lambda pdf: _wrapped_captions(pdf, case=case))
    assert _read(data, keep_paired_actions=False) == _read(data, keep_wrapped_captions=False)
    current = _read(data)
    assert current["pdf_paired_actions"]
    before, left, first, right, second, after = current["blocks"]
    assert before["text"] == "Compare the terminals." and after["text"] == "Seat the plugs."
    assert left["caption"] == "Figure 1: Alternator harness"
    assert right["caption"] == "Figure 2: Starter harness"
    single = _read(_create_pdf(lambda pdf: _wrapped_captions(pdf, 1, case)))
    assert first == second == single["blocks"][2] and first["kind"] == "text"


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("side", ["above", "below"])
def test_paired_actions_keep_their_columns_and_replay(capture_fixture, container, side):
    actions = ["tighten bolts to 20 Nm", "wear gloves"]

    def draw(pdf):
        _wrapped_captions(pdf, 2, side, tails=actions)
        pdf.showPage()
        _wrapped_captions(pdf, 3, side, image_start=1,
                          tails=["connector at pin 1", "reinstall the battery", "torque bolts to 10 Nm"])

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    current = capture_source_article(context, **options)
    assert len(current.source_images) == 5
    blocks = current.source_document["blocks"]
    assert "_pdf_instruction" not in repr(blocks)
    pictures = [block for block in blocks if block["type"] == "image"]
    for picture, number in zip(pictures, [5, 6, 1, 2, 3], strict=True):
        raster, _ = capture_fixture.objects.data[picture["storage_key"]]
        with Image.open(BytesIO(raster)) as image:
            assert image.convert("RGB").tobytes() == _row_image(number).getRGBData()
    assert blocks[7]["caption"] == "Figure 1: Alternator harness connector at pin 1"
    for start, label, action in [(1, "1: Alternator", actions[0]), (3, "2: Starter", actions[1]),
                                 (8, "2: Starter", "reinstall the battery"),
                                 (10, "3: Battery", "torque bolts to 10 Nm")]:
        first, second = blocks[start:start + 2]
        text, picture = (first, second) if side == "above" else (second, first)
        assert picture["caption"] == f"Figure {label} harness"
        assert text["type"] == "paragraph" and text["text"] == action
        assert current.source_body.count(action) == 1
    pinned = replace(context, legacy_published_pdf_paired_action_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    assert len(prior.source_images) == 4
    assert any(b.get("caption", "").endswith(" harness reinstall the battery")
               for b in prior.source_document["blocks"])
    for capture, layout in [(prior, PDF_CAPTION_INSTRUCTION_LAYOUT), (current, PDF_PAIRED_ACTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
@pytest.mark.parametrize("paint", ["rows", "reverse-tails"])
@pytest.mark.parametrize("tails", [None, ["wear gloves", "wear gloves"], ["tighten bolts to 20 Nm", "wear gloves"]])
def test_rowwise_caption_lines_match_the_column_projection(paint, tails):
    result = _read(_create_pdf(lambda pdf: _wrapped_captions(pdf, tails=tails, paint=paint)))
    column = _read(_create_pdf(lambda pdf: _wrapped_captions(pdf, tails=tails)))
    assert result["blocks"] == column["blocks"]
    assert result["pdf_rowwise_captions"] and "pdf_rowwise_captions" not in column


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("side", ["above", "below"])
def test_rowwise_caption_lines_replay_across_pages(capture_fixture, container, side):
    def draw(pdf):
        _wrapped_captions(pdf, 2, side, image_start=1, tails=["tighten bolts to 20 Nm", "wear gloves"])
        pdf.showPage()
        _wrapped_captions(pdf, 3, side, paint="reverse-tails",
                          tails=["connector at pin 1", "disconnect the battery", "connector at pin 3"])

    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(draw))
    digest = sha256(root).hexdigest()
    current = capture_source_article(context, **options)
    assert len(current.source_images) == 5
    blocks = current.source_document["blocks"]
    before, left, first, second, right, after = blocks[-6:]
    assert before["text"] == "Compare the terminals." and after["text"] == "Seat the plugs."
    text, middle = (first, second) if side == "above" else (second, first)
    assert text["text"] == "disconnect the battery" and current.source_body.count(text["text"]) == 1
    assert left["caption"] == "Figure 1: Alternator harness connector at pin 1"
    assert middle["caption"] == "Figure 2: Starter harness"
    assert right["caption"] == "Figure 3: Battery harness connector at pin 3"
    for number, picture in enumerate((left, middle, right), start=5):
        raster, _ = capture_fixture.objects.data[picture["storage_key"]]
        with Image.open(BytesIO(raster)) as image:
            assert image.convert("RGB").tobytes() == _row_image(number).getRGBData()
    pinned = replace(context, legacy_published_pdf_rowwise_caption_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    assert len(prior.source_images) == 3 and prior.source_document["blocks"][:6] == blocks[:6]
    for capture, layout in [(prior, PDF_PAIRED_ACTION_LAYOUT), (current, PDF_ROWWISE_CAPTION_LAYOUT)]:
        parent, = [r for r in capture.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_caption_pair_layout"] == layout
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint


@requires_layout
@pytest.mark.parametrize("case, paint", [("offset", "rows"), ("far", "rows"), ("below", "interrupted")])
def test_rowwise_caption_lines_require_intact_rows_and_measured_columns(case, paint):
    data = _create_pdf(lambda pdf: _wrapped_captions(pdf, case=case, paint=paint))
    assert _read(data) == _read(data, keep_wrapped_captions=False)


@requires_layout
@pytest.mark.parametrize("case", ["offset", "far", "reversed"])
@pytest.mark.parametrize("tails", [None, ["tighten bolts to 20 Nm", "disconnect the battery"]])
def test_unproven_wrapped_captions_preserve_the_previous_projection(case, tails):
    data = _create_pdf(lambda pdf: _wrapped_captions(pdf, case=case, tails=tails))
    assert _read(data) == _read(data, keep_wrapped_captions=False)


def _marked_picture(pdf, case="arrow"):
    pdf.drawString(72, 720, "Disconnect the highlighted plug.")
    if case == "before":
        pdf.circle(258, 583, 11)
    _picture(pdf, ImageReader(Image.new("RGB", (240, 160), "white")))
    pdf.setLineWidth(2)
    pdf.setStrokeColor("red")
    if case == "arrow":
        pdf.circle(258, 583, 11)
        pdf.line(304, 619, 267, 591)
        pdf.line(267, 591, 268, 599)
        pdf.line(267, 591, 275, 592)
    elif case == "outside":
        pdf.line(48, 600, 96, 600)
    elif case == "crossing":
        pdf.circle(258, 583, 11)
        pdf.line(109, 583, 247, 583)
    elif case == "rotated":
        pdf.saveState()
        pdf.translate(258, 583)
        pdf.rotate(30)
        pdf.line(0, 0, 22, 0)
        pdf.restoreState()
    pdf.drawCentredString(282, 486, "Figure 4: Plug position")
    pdf.drawString(72, 424, "Inspect the terminal.")


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_embedded_bitmap_keeps_painted_arrows_and_replays_prior_layout(capture_fixture, container):
    from autodata_ingestion.pdf_figure_order import _render_labelled_crop

    data = _create_pdf(_marked_picture)
    context, root, options = _provide_pdf(capture_fixture, container, data)
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_mark_roots=frozenset({digest}))
    original = capture_source_article(pinned, **options)
    result = capture_source_article(context, **options)
    assert result.source_body == original.source_body
    parent, = [r for r in result.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_figure_mark_layout"] == PDF_FIGURE_MARK_LAYOUT
    assert all("pdf_figure_mark_layout" not in r for r in original.resource_manifest)
    before, figure, after = result.source_document["blocks"]
    assert before["text"] == "Disconnect the highlighted plug."
    assert figure["caption"] == "Figure 4: Plug position"
    assert after["text"] == "Inspect the terminal."
    raster, mime = capture_fixture.objects.data[figure["storage_key"]]
    assert mime == "image/png"
    reference = _render_labelled_crop(data, 1, (182, 137, 382, 287))
    with Image.open(BytesIO(raster)) as image, Image.open(BytesIO(reference)) as expected:
        assert image.size == (600, 450)
        rgb = image.convert("RGB")
        assert rgb.tobytes() == expected.convert("RGB").tobytes()
        for x, y in [(247, 583), (285, 605), (268, 596), (272, 592)]:
            assert rgb.getpixel(((x - 182) * 3, (655 - y) * 3)) == (255, 0, 0)
    old = original.source_document["blocks"][1]
    with Image.open(BytesIO(capture_fixture.objects.data[old["storage_key"]][0])) as plain:
        assert plain.size == (240, 160) and plain.convert("RGB").getcolors() == [(240 * 160, (255, 255, 255))]
    assert capture_source_article(pinned, **options).source_fingerprint == original.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == result.source_fingerprint


@requires_layout
@requires_rendering
def test_only_the_marked_image_is_rendered_in_a_side_by_side_pair():
    def draw(pdf):
        pdf.drawString(72, 720, "Check both seals.")
        _picture(pdf, _image(9), x=321)
        _picture(pdf, _image(8), x=72)
        pdf.saveState()
        pdf.translate(440, 570)
        pdf.scale(1.2, 1.5)
        pdf.setFillColor("red")
        pdf.rect(-10, -10, 20, 20, stroke=0, fill=1)
        pdf.restoreState()
        pdf.drawString(72, 460, "Fit the right seal.")

    _, left, right, _ = _read(_create_pdf(draw))["blocks"]
    with Image.open(BytesIO(base64.b64decode(left["url"].split(",", 1)[1]))) as image:
        assert image.size == (96, 96)
    with Image.open(BytesIO(base64.b64decode(right["url"].split(",", 1)[1]))) as image:
        assert image.size == (600, 450)
        assert image.convert("RGB").getpixel(((440 - 321) * 3, (655 - 570) * 3)) == (255, 0, 0)


@requires_layout
@pytest.mark.parametrize("case", ["before", "outside", "crossing", "rotated", "renderer-failed", "oversize"])
def test_unproven_or_unrenderable_marks_keep_embedded_figure_and_caption(monkeypatch, case):
    def render(*_):
        if case == "renderer-failed":
            raise OSError("renderer offline")
        if case == "oversize":
            return None
        pytest.fail("unproven mark reached renderer")

    monkeypatch.setattr("autodata_ingestion.pdf_figure_order._render_labelled_crop", render)
    mode = "arrow" if case in ("renderer-failed", "oversize") else case
    result = _read(_create_pdf(lambda pdf: _marked_picture(pdf, mode)))
    assert "pdf_figure_marks" not in result
    before, figure, after = result["blocks"]
    assert before["text"] == "Disconnect the highlighted plug."
    assert figure["caption"] == "Figure 4: Plug position"
    assert after["text"] == "Inspect the terminal."
    with Image.open(BytesIO(base64.b64decode(figure["url"].split(",", 1)[1]))) as image:
        assert image.size == (240, 160)


def _layered_harness(pdf, case="inline"):
    pdf.drawString(72, 720, "Locate connector A in Figure 4.")
    bitmap = Image.new("RGB", (400, 300), "white")
    housings = ImageDraw.Draw(bitmap)
    for left in (24, 276):
        housings.rectangle((left, 34, left + 100, 270), outline="black", width=3)
    _picture(pdf, ImageReader(bitmap))

    def prose():
        if case != "no-caption":
            pdf.drawCentredString(282, 486, "Figure 4: Test harness")
        pdf.drawString(72, 425, "Check the pins for corrosion.")

    if case == "after":
        prose()
    rows = [(621, "red"), (580, "blue"), (539, "black")]
    for pin, (y, color) in enumerate(rows, 1):
        pdf.setFillColor(color)
        pdf.setStrokeColor(color)
        pdf.setLineWidth(2)
        pdf.drawString(202, y - 4, f"A-{pin:02}" if case == "hyphenated" else f"A{pin}")
        if case == "invisible" and pin == 2:
            pdf.setFillColor("white")
        pdf.drawString(348, y - 4, f"B{pin}")
        pdf.circle(232, y, 5)
        pdf.circle(332, y, 5)
        pdf.line(237, y, 327, y)
    if case == "crossing":
        pdf.line(100, 621, 222, 621)
    if case == "overlap":
        pdf.drawString(203, 616, "C4")
    if case == "instruction":
        pdf.drawString(206, 600, "Do not disconnect.")
    if case != "after":
        prose()
    if case == "duplicate":
        pdf.drawString(72, 380, "A1")


@requires_layout
@requires_rendering
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
@pytest.mark.parametrize("case", ["inline", "after"])
def test_layered_pdf_keeps_the_wires_pin_labels_and_caption_together(capture_fixture, container, case):
    from autodata_ingestion.diagram_render import _trace_matches, render_diagram
    from autodata_ingestion.pdf_figure_order import _render_labelled_crop

    data = _create_pdf(lambda pdf: _layered_harness(pdf, case))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_marked_label_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    assert not prior.source_images and "A1" in prior.source_body and "B3" in prior.source_body
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == current.source_fingerprint
    parent, = [r for r in current.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_figure_mark_layout"] == PDF_MARKED_LABEL_LAYOUT
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    before, figure, after = current.source_document["blocks"]
    assert before["text"] == "Locate connector A in Figure 4."
    assert figure["type"] == "image" and figure["caption"] == "Figure 4: Test harness"
    assert after["text"] == "Check the pins for corrosion."
    assert "A1" not in current.source_body and current.source_body.count(figure["caption"]) == 1
    normalized = normalize_procedure_article({
        "title": "Connector inspection", "normalized_document": current.source_document,
        "steps": current.source_steps, "body": current.source_body,
    }, resource_manifest=current.resource_manifest)
    assert normalized["normalized_document"] == current.source_document
    raster, mime = capture_fixture.objects.data[figure["storage_key"]]
    assert mime == "image/png"
    reference = _render_labelled_crop(data, 1, (182, 137, 382, 287))
    trace = render_diagram(raster)
    assert trace and trace.kind == "trace"
    with Image.open(BytesIO(raster)) as image, Image.open(BytesIO(reference)) as expected:
        assert image.size == (600, 450)
        assert image.convert("RGB").tobytes() == expected.convert("RGB").tobytes()
        assert _trace_matches(expected, trace.svg)
        for y, color in ((621, (255, 0, 0)), (580, (0, 0, 255)), (539, (0, 0, 0))):
            row = (655 - y) * 3
            assert all(image.getpixel((x, row)) == color for x in range(165, 435))


@requires_layout
@requires_rendering
def test_version_one_figure_marks_replay_on_mixed_pages(capture_fixture):
    def draw(pdf):
        _marked_picture(pdf)
        pdf.showPage()
        _layered_harness(pdf)

    context, root, options = _provide_pdf(capture_fixture, "linked", _create_pdf(draw))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_marked_label_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    for result, version in [(prior, PDF_FIGURE_MARK_LAYOUT), (current, PDF_MARKED_LABEL_LAYOUT)]:
        parent, = [r for r in result.resource_manifest if r.get("sha256") == digest]
        assert parent["pdf_figure_mark_layout"] == version
    assert prior.source_document["blocks"][:3] == current.source_document["blocks"][:3]
    assert len(current.source_images) == 2 and len(prior.source_images) == 1
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint


@requires_layout
@pytest.mark.parametrize("case", [
    "crossing", "overlap", "instruction", "duplicate", "no-caption", "invisible", "renderer-failed", "hyphenated",
])
def test_unverified_layered_pictures_preserve_the_prior_text_projection(monkeypatch, case):
    from autodata_ingestion import pdf_figure_order

    data = _create_pdf(lambda pdf: _layered_harness(pdf, case))
    resource = SourceResource.from_bytes("fixture:pdf", "fixture", data, "application/pdf")
    prior = adapt_bound_pdf_embed(
        resource, keep_pdf_figure_order=True, keep_multiple_pdf_figures=True,
        keep_compact_pdf_figures=True, keep_pdf_reading_order=True, keep_marked_labels=False,
    )
    if case == "renderer-failed":
        monkeypatch.setattr(pdf_figure_order, "_render_labelled_crop", lambda *_: None)
    assert _read(data) == prior
    assert any(b.get("text") == "B2" for b in prior["blocks"])


@requires_layout
@requires_rendering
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


def _tight_line(page, x, y, text, width):
    line = page.beginText(x, y)
    line.setFont("Helvetica", 14.4)
    line.setHorizScale(100 * width / page.stringWidth(text, "Helvetica", 14.4))
    line.textOut(text)
    page.drawText(line)


def _tight_page(page):
    _tight_line(page, 77.6, 747, "Display configuration", 131.3)
    _tight_line(page, 321, 747, "Select the item named “Maintenance", 198.5)
    _tight_line(page, 321, 733.2, "Options”", 48.7)
    page.showPage()
    _tight_line(page, 72, 705, "Note: Before removing the pump, check the seal and mounting face for any signs of", 424)
    _tight_line(page, 72, 691.2, "damage.", 39)
    _picture(page, _image(8))
    _tight_line(page, 90, 455, "1. After the engine cools, inspect the seal for any visible scratches and", 447)
    _tight_line(page, 108, 441.2, "follow the recommended steps in the procedure identified in this manual as", 409)
    _tight_line(page, 108, 427.4, "Pump Removal.", 86)
    _tight_line(page, 90, 403.8, "2. Set the parking brake and make sure the vehicle is stationary.", 446)
    _tight_line(page, 108, 390, "When changing the display, find the two control buttons labeled", 380)
    _tight_line(page, 108, 376.2, "“Continue” and “Cancel” and choose the former (the control on", 408.5)
    _tight_line(page, 108, 362.4, "the left side).", 75)
    _tight_line(page, 90, 325, "Note: Perform the following check after the vehicle has completely cooled and", 438)
    _tight_line(page, 90, 311.2, "all surfaces are clean. Inspect the gasket around its entire circumference for", 428)
    _tight_line(page, 90, 297.4, "signs of wear.", 78)


@requires_layout
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_measured_soft_wraps_replay_the_original_lines_and_keep_the_figure(capture_fixture, container):
    context, root, options = _provide_pdf(capture_fixture, container, _create_pdf(_tight_page))
    digest = sha256(root).hexdigest()
    pinned = replace(context, legacy_published_pdf_soft_wrap_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    current = capture_source_article(context, **options)
    parent, = [entry for entry in prior.resource_manifest if entry["sha256"] == digest]
    assert parent["pdf_reading_layout"] == PDF_READING_LAYOUT and "pdf_soft_wrap_layout" not in parent
    assert current.resource_manifest == [
        {**entry, "pdf_soft_wrap_layout": PDF_SOFT_WRAP_LAYOUT} if entry == parent else entry
        for entry in prior.resource_manifest
    ]
    old = prior.source_document["blocks"]
    blocks = current.source_document["blocks"]
    assert len(old) == 13
    assert [block["type"] for block in blocks] == [
        "paragraph", "callout", "image", "step", "step", "paragraph", "callout",
    ]
    assert blocks[1]["label"] == blocks[6]["label"] == "Note"
    assert blocks[2]["storage_key"] == old[4]["storage_key"]
    assert blocks[0]["text"].endswith("“Maintenance Options”")
    assert blocks[3]["text"].endswith("as Pump Removal.")
    assert blocks[5]["text"].endswith("(the control on the left side).")
    normalized = normalize_procedure_article({
        "title": "Display configuration", "normalized_document": current.source_document,
        "steps": current.source_steps, "body": current.source_body,
    }, resource_manifest=current.resource_manifest)
    assert normalized["normalized_document"] == current.source_document
    for new, originals in [(0, (0, 1)), (1, (2, 3)), (3, (5, 6)), (4, (7,)), (5, (8, 9, 10)), (6, (11, 12))]:
        assert blocks[new]["text"] == " ".join(old[index]["text"] for index in originals)
    assert prior.source_fingerprint != current.source_fingerprint
    for replay, original in ((pinned, prior), (context, current)):
        captured = capture_source_article(replay, **options)
        assert captured.source_fingerprint == original.source_fingerprint
        assert captured.source_document == original.source_document


@requires_layout
@pytest.mark.parametrize("case", ["left-text", "other-row", "third-column", "unaligned", "gap", "duplicate"])
def test_split_quotation_requires_full_unique_baseline_evidence(monkeypatch, case):
    from autodata_ingestion import pdf_figure_order

    def draw(page):
        for y in ([747, 680] if case == "duplicate" else [747]):
            _tight_line(page, 77.6, y, "Display configuration", 131.3)
            if case == "third-column":
                _tight_line(page, 245, y, "Menu", 40)
            _tight_line(page, 321, y, "Select the item named “Maintenance", 198.5)
            _tight_line(page, 324 if case == "unaligned" else 321, y - (16 if case == "gap" else 13.8), "Options”", 48.7)

    data = _create_pdf(draw)
    if case in ("left-text", "other-row"):
        layout = pdf_figure_order.native_pdf_layout(data, 1)
        first = layout[1].find(".//{*}line")
        if case == "left-text":
            first.find("{*}word").text = "Different"
        else:
            first.set("yMin", str(float(first.get("yMin")) - 1))
        monkeypatch.setattr(pdf_figure_order, "native_pdf_layout", lambda *_: layout)
    result = _read(data)
    assert "pdf_soft_wraps" not in result
    assert result["blocks"][-1]["text"] == "Options”"


@requires_layout
@pytest.mark.parametrize("before, after", [
    ("Note: Check the seal and the mounting surface.", "damage."),
    ("Note: Check the seal and mounting face for signs of", "2. Remove the seal."),
    ("Note: Check the seal and mounting face for signs of", "Caution: Hot components."),
    ("Note: Check the seal and mounting face for signs of", "Pump Removal."),
    ("Note: Check the seal and mounting face for signs of", "Figure 4: Seal position"),
    ("Note: Check the seal and mounting face for signs of", "Service"),
])
def test_soft_wrap_keeps_separate_notes_steps_headings_and_captions(before, after):
    def draw(page):
        _tight_line(page, 72, 705, before, 424)
        _tight_line(page, 72, 691.2, after, 130)

    result = _read(_create_pdf(draw))
    assert len(result["blocks"]) == 2 and "pdf_soft_wraps" not in result


@pytest.mark.parametrize("blank", ["", "   "])
def test_soft_wrap_ignores_blank_rows(blank):
    from xml.etree.ElementTree import Element
    from autodata_ingestion.pdf_figure_order import native_pdf_soft_wraps

    lines = [blank, "Options”"]
    segments = [{"kind": "text", "text": line} for line in lines]
    assert native_pdf_soft_wraps(Element("page", width="612"), "\n".join(lines), segments, []) == []


@pytest.mark.parametrize("gap, consumed, expected", [
    (1, None, ["note", "image", "text"]),
    (0, ((), (0,)), ["image", "text"]),
    (2, ((1,), ()), ["note", "image"]),
])
def test_soft_wrap_cannot_cross_a_figure_or_consume_its_labels(gap, consumed, expected):
    figure = {"page": 1, "image_id": "diagram"}
    if consumed:
        figure["_pdf_consumed"] = consumed
    data = {"text": "Note: Inspect the seal for\ndamage.", "soft_wraps": [1], "images": [figure]}
    row = source_adapters.NormalizationCandidate("document_text", "fixture", data, "page:1")
    artifact = source_adapters.SourceArtifact(
        "document", "fixture", "fixture", "application/pdf", "fixture", {}, b"", {}, (row,),
    )
    result = source_adapters._bound_pdf_blocks(artifact, {"diagram": (gap, 2, 0)}, keep_pdf_reading_order=True)
    assert [block["kind"] for block in result["blocks"]] == expected
    assert "pdf_soft_wraps" not in result and "pdf_reading_layout" not in result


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


_BULLETIN = "01 02 03_EXAMPLE REPAIR FIXTURE CHECK"
_COPYRIGHT = "Copyright ©2025 ABC of North America, Inc."


def _printed_bulletin(pdf, *, footer="about:blank ", split=False, case="normal"):
    count = 3 if footer else 4
    for page in range(1, count + 1):
        pdf.setFont("Helvetica", 8)
        stamp = "12/12/25, 9:48 AM"
        title = _BULLETIN
        number = page
        if case == "service-date":
            title = "SERVICE DATE"
        if case == "invalid-date":
            stamp = "2/30/25, 9:48 AM"
        if page == 2:
            if case == "changed-title":
                title += " REVISION"
            if case == "changed-time":
                stamp = "12/12/25, 9:49 AM"
            if case == "wrong-folio":
                number = 1
        # Browser print engines paint the footer before the article itself.
        if split:
            pdf.drawString(16, 775, stamp)
            pdf.drawCentredString(306, 775, title)
            if footer:
                pdf.drawString(16, 12, footer.strip())
            pdf.drawRightString(596, 12, f"{number}/{count}")
        else:
            pdf.drawString(16, 775, stamp + " " + title)
            pdf.drawString(16, 12, f"{footer}{number}/{count}")
        pdf.setFont("Helvetica", 12)
        if page == 1:
            pdf.drawString(52, 720, "Service date: 1/2/25, 9:48 AM")
            pdf.drawString(52, 700, "Inspect the connector in Figure 1.")
            _picture(pdf, _image(9))
            pdf.drawCentredString(282, 486, "Figure 1: Circuit connector")
            pdf.drawString(52, 440, "Warning: Disconnect the power supply.")
        elif not footer:
            pdf.drawString(52, 720, f"Inspect terminal {page}.")
            pdf.drawString(52, 692, "1/4")
        notice = _COPYRIGHT
        if page == 2 and case == "distinct":
            notice = "Copyright ©2024 ABC of North America, Inc."
        pdf.drawString(52, 52, notice)
        if page < count:
            pdf.showPage()


@requires_layout
@pytest.mark.parametrize("footer, split", [("about:blank ", False), ("", False), ("about:blank ", True)])
@pytest.mark.parametrize("container", ["direct", "wrapped", "linked"])
def test_printed_bulletin_keeps_service_content_and_replays(capture_fixture, container, footer, split):
    data = _create_pdf(lambda pdf: _printed_bulletin(pdf, footer=footer, split=split))
    context, root, options = _provide_pdf(capture_fixture, container, data)
    digest = sha256(root).hexdigest()
    result = capture_source_article(context, **options)
    assert "12/12/25" not in result.source_body and "about:blank" not in result.source_body
    blocks = result.source_document["blocks"]
    title, date, instruction, picture, warning, *more, notice = blocks
    assert title["type"] == "heading" and title["text"] == _BULLETIN
    assert date["text"] == "Service date: 1/2/25, 9:48 AM"
    assert instruction["text"] == "Inspect the connector in Figure 1."
    assert picture["caption"] == "Figure 1: Circuit connector"
    assert warning["text"] == "Warning: Disconnect the power supply."
    assert [b["text"] for b in more] == ([] if footer else [
        "Inspect terminal 2.", "1/4", "Inspect terminal 3.", "1/4", "Inspect terminal 4.", "1/4",
    ])
    assert notice["text"] == _COPYRIGHT and notice["protected_text"]
    assert result.source_body.count(_COPYRIGHT) == result.source_body.count(_BULLETIN) == 1
    raster, _ = capture_fixture.objects.data[picture["storage_key"]]
    with Image.open(BytesIO(raster)) as image:
        assert image.convert("RGB").tobytes() == _image(9).getRGBData()
    assert capture_fixture.objects.data[f"sources/{digest[:16]}/{digest}"][0] == root
    normalized = normalize_procedure_article({
        "title": "Repair fixture", "normalized_document": result.source_document,
        "steps": result.source_steps, "body": result.source_body,
    }, resource_manifest=result.resource_manifest)
    assert normalized["normalized_document"] == result.source_document
    pinned = replace(context, legacy_published_pdf_print_margin_roots=frozenset({digest}))
    prior = capture_source_article(pinned, **options)
    assert prior.source_body.count(_BULLETIN) == (3 if footer else 4)
    assert all("pdf_print_margin_layout" not in r for r in prior.resource_manifest)
    parent, = [r for r in result.resource_manifest if r.get("sha256") == digest]
    assert parent["pdf_print_margin_layout"] == PDF_PRINT_MARGIN_LAYOUT
    assert capture_source_article(pinned, **options).source_fingerprint == prior.source_fingerprint
    assert capture_source_article(context, **options).source_fingerprint == result.source_fingerprint


@pytest.mark.parametrize("case", ["service-date", "invalid-date", "changed-title", "changed-time", "wrong-folio"])
def test_printed_bulletin_requires_an_exact_complete_sequence(case):
    data = _create_pdf(lambda pdf: _printed_bulletin(pdf, footer="", case=case))
    assert _read(data) == _read(data, clean_pdf_print_margins=False)


def test_printed_bulletin_keeps_different_notices_and_cleans_native_preview():
    data = _create_pdf(lambda pdf: _printed_bulletin(pdf, case="distinct"))
    previews = []
    result = _read(data, on_native_text=previews.append)
    preview = "\n".join(text for _, text in previews[0])
    assert "about:blank" not in preview and "12/12/25" not in preview
    assert preview.count(_BULLETIN) == 1 and "1/2/25, 9:48 AM" in preview
    notices = [b["text"] for b in result["blocks"] if b.get("text", "").startswith("Copyright")]
    assert notices == [_COPYRIGHT, _COPYRIGHT.replace("2025", "2024"), _COPYRIGHT]


def _printed_sib(pdf, toolbar, heading="- SIB 01 02 03", title="EXAMPLE REPAIR FIXTURE CHECK"):
    for page in range(1, 4):
        pdf.setFont("Helvetica", 8)
        pdf.drawString(16, 775, f"1/2/25, 9:48 AM {_BULLETIN}")
        pdf.drawString(16, 12, f"about:blank {page}/3")
        if page == 1:
            pdf.setFont("Helvetica", 12)
            if toolbar:
                pdf.drawString(52, 740, toolbar)
            pdf.drawString(52, 720, heading)
            pdf.drawString(52, 700, title)
            pdf.drawString(52, 680, "2025-01-02")
            pdf.drawString(52, 655, "Inspect the wiring.")
        pdf.drawString(52, 52, _COPYRIGHT)
        if page < 3:
            pdf.showPage()


@pytest.mark.parametrize("toolbar", ["arrow_back  print share  star_border", "arrow_backprintsharestar_border", ""])
def test_printed_sib_retains_existing_headings_and_issue_date(capture_fixture, toolbar):
    data = _create_pdf(lambda pdf: _printed_sib(pdf, toolbar))
    context, _, options = _provide_pdf(capture_fixture, "linked", data)
    result = capture_source_article(context, **options)
    assert [(block["type"], block["text"]) for block in result.source_document["blocks"]] == [
        ("heading", "SIB 01 02 03"), ("heading", "EXAMPLE REPAIR FIXTURE CHECK"),
        ("paragraph", "2025-01-02"), ("paragraph", "Inspect the wiring."), ("paragraph", _COPYRIGHT),
    ]
    assert [b["text"] for b in result.source_document["blocks"] if b.get("protected_text")] == [
        "2025-01-02", _COPYRIGHT,
    ]
    preview = []
    _read(data, on_native_text=preview.append)
    body = "\n".join(text for _, text in preview[0])
    assert "arrow_back" not in body and body.count("EXAMPLE REPAIR FIXTURE CHECK") == 1
    assert body.count("SIB 01 02 03") == body.count("2025-01-02") == body.count(_COPYRIGHT) == 1


def test_printed_sib_protects_issue_date_without_layout(capture_fixture):
    data = _create_pdf(lambda pdf: _printed_sib(pdf, ""))
    context, _, options = _provide_pdf(capture_fixture, "linked", data)
    with patch("autodata_ingestion.pdf_figure_order.native_pdf_layout", return_value={}):
        result = capture_source_article(context, **options)
    protected = [block["text"] for block in result.source_document["blocks"] if block.get("protected_text")]
    assert protected == ["2025-01-02", _COPYRIGHT]


@pytest.mark.parametrize("override", [
    {"heading": "- SIB 01 02 04"}, {"title": "ANOTHER FIXTURE"}, {"toolbar": "arrow_back print share star_border STOP"},
])
def test_printed_sib_preserves_ambiguous_toolbar_text(override):
    values = {"toolbar": "arrow_back print share star_border", **override}
    data = _create_pdf(lambda pdf: _printed_sib(pdf, **values))
    assert values["toolbar"] in [block.get("text") for block in _read(data)["blocks"]]
