"""Evidence checks for Workshop's optional geometry and raster projections."""

from hashlib import sha256
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageDraw

from autodata_ingestion import diagram_ingestion as ingestion
from autodata_ingestion.diagram_render import _same_ink, _trace_matches, render_diagram
from autodata_ingestion.svg_rasterization import rasterize_svg


def wiring():
    sheet = Image.new("RGB", (300, 160), "white")
    pen = ImageDraw.Draw(sheet)
    pen.line([(10, 25), (220, 25), (220, 150)], fill="#bc0102", width=2)
    pen.line([(70, 5), (70, 18)], fill="blue", width=2)
    pen.line([(70, 32), (70, 90)], fill="blue", width=2)
    pen.ellipse((209, 14, 231, 36), fill="black")
    pen.rectangle((50, 90, 90, 140), outline="blue", width=3)
    out = BytesIO()
    sheet.save(out, format="PNG")
    return out.getvalue()


def test_wiring_trace_preserves_connections_and_refuses_a_changed_conductor():
    data = wiring()
    result = render_diagram(data)
    assert (result.width, result.height, result.kind) == (300, 160, "trace")
    assert b"#bc0102" in result.svg and b"<image" not in result.svg
    with Image.open(BytesIO(data)) as source:
        assert _trace_matches(source, result.svg)
        assert not _trace_matches(source, result.svg.replace(b"#bc0102", b"#bca102"))
        original = source.convert("RGBA")
        missing_junction = original.copy()
        ImageDraw.Draw(missing_junction).ellipse((209, 14, 231, 36), fill="white")
        assert not _same_ink(original, missing_junction)


@pytest.mark.parametrize("format_name", ["GIF", "PNG"])
def test_indexed_wiring_proof_ignores_file_metadata_but_checks_every_pixel(format_name):
    output = BytesIO()
    with Image.open(BytesIO(wiring())) as image:
        image.convert("P", palette=Image.Palette.ADAPTIVE).save(output, format=format_name, dpi=(100, 100))
    result = render_diagram(output.getvalue())
    assert result and result.kind == "trace"
    with Image.open(BytesIO(output.getvalue())) as original:
        assert original.info and _trace_matches(original, result.svg)
        changed = original.convert("RGBA")
        changed.putpixel((0, 0), (254, 255, 255, 255))
        assert not _trace_matches(changed, result.svg)
        changed.putpixel((0, 0), (255, 255, 255, 0))
        assert not _trace_matches(changed, result.svg)


def test_geometry_ignores_png_dpi_but_rejects_an_rgb_or_alpha_change():
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="300" height="160">
        <rect width="300" height="160" fill="white"/>
        <text x="30" y="38" font-size="22">Connection 7255</text>
        <path d="M12 27H45V108" stroke="red" fill="none"/></svg>"""
    pinned = rasterize_svg(svg)
    baseline = render_diagram(pinned, svg)
    assert baseline and baseline.kind == "geometry"
    with Image.open(BytesIO(pinned)) as source:
        image = source.convert("RGBA")

    def render():
        output = BytesIO()
        image.save(output, format="PNG", dpi=(100, 100))
        return render_diagram(output.getvalue(), svg)

    assert render() == baseline
    for pixel in ((254, 255, 255, 255), (255, 255, 255, 254)):
        image.putpixel((0, 0), pixel)
        result = render()
        assert result is None or result.kind == "trace"


def test_trace_of_transparent_png_ignores_invisible_color_noise():
    image = Image.new("RGBA", (180, 90))
    for y in range(image.height):
        for x in range(image.width):
            image.putpixel((x, y), (x, y, 32, 0))
    ImageDraw.Draw(image).line([(15, 15), (100, 15), (100, 78)], fill="blue", width=2)
    output = BytesIO()
    image.save(output, format="PNG")
    result = render_diagram(output.getvalue())
    assert result and result.kind == "trace"
    assert _trace_matches(image, result.svg)
    image.putpixel((15, 15), (0, 0, 254, 255))
    assert not _trace_matches(image, result.svg)


def test_geometry_keeps_long_wire_labels_over_their_terminals():
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="640" height="260">
       <rect width="640" height="260" fill="white"/>
       <path d="M 32 50 H 530 V 185" fill="none" stroke="blue"/>
       <text x="32" y="40" font-size="22">12V Power Distribution Ground Connection 7255</text>
       <text x="350" y="210" font-size="22">Instrument Panel Harness</text></svg>"""
    result = render_diagram(rasterize_svg(svg), svg)
    assert result is not None and result.kind == "geometry"
    assert b"<text" not in result.svg and b"<image" not in result.svg
    with Image.open(BytesIO(rasterize_svg(svg))) as expected:
        with Image.open(BytesIO(rasterize_svg(result.svg))) as proof:
            assert _same_ink(expected.convert("RGBA"), proof.convert("RGBA"))


def test_geometry_uses_only_rendered_outlines_and_pinned_raster():
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="640" height="240">
        <metadata>private</metadata>
        <a href="https://example.org/"><path d="M 10 20 L 180 20 L 180 90" stroke="red" fill="none"/>
        <text x="30" y="85" font-size="16">Pin 6</text></a>
        </svg>"""
    data = rasterize_svg(svg)
    result = render_diagram(data, svg)
    assert result is not None and result.kind == "geometry"
    assert result.svg.startswith(b"<svg ") and b"<path " in result.svg
    for forbidden in (b"private", b"example.org", b"<a ", b"<text", b"<image", b"<?xml", b"Pin 6"):
        assert forbidden not in result.svg
    changed = render_diagram(data, svg.replace(b"Pin 6", b"Pin 8"))
    assert changed is None or changed.kind == "trace"


@pytest.mark.parametrize("raster,original", [
    (b"not an image", b""),
    (wiring(), b'<svg width="1" height="1"><script/></svg>'),
    (wiring(), b'<svg width="1" height="1"><image href="https://example.org"/></svg>'),
])
def test_untrusted_inputs_cannot_reach_the_reader(raster, original):
    assert render_diagram(raster, original) is None
    assert render_diagram(raster, timeout=0) is None


class MemoryObjects:
    def __init__(self, data):
        self.digest = sha256(data).hexdigest()
        self.key = ingestion._key(self.digest)
        self.blobs = {self.key: data}
        self.image = {"content_sha256": self.digest, "storage_key": self.key, "status": "available"}
        self.asset = {"role": "embedded_asset", "media_type": "image/png",
                      "sha256": self.digest, "object_key": self.key}

    def put_object(self, key, data, media_type):
        assert media_type == "image/svg+xml"
        assert key == ingestion._key(sha256(data).hexdigest())
        self.blobs[key] = data

    def get_replay_asset(self, key, *, max_bytes):
        assert len(self.blobs[key]) <= max_bytes
        return self.blobs[key]


def test_embedded_pdf_figure_enrichment_rechecks_permissions_and_reuses_metadata(monkeypatch):
    objects = MemoryObjects(wiring())
    repo = MagicMock()
    update = repo.connect.return_value.__enter__.return_value.execute
    update.return_value.rowcount = 1
    state = {objects.digest: {"complete": False, "media_type": "image/png"}}
    allowed = True

    def eligible(conn, digests, *, lock=False):
        assert set(digests) == {objects.digest}
        return state if allowed or not lock else {}

    monkeypatch.setattr(ingestion, "_eligible", eligible)

    def run(stopped=False):
        return ingestion.enrich_diagrams(repo, objects, [objects.image] * 2, [objects.asset] * 2,
                                         stopped=lambda: stopped)

    assert run(stopped=True) == 0 and len(objects.blobs) == 1
    allowed = False
    assert run() == 0
    update.assert_not_called()
    allowed = True
    assert run() == 1
    metadata, digest, key, _ = update.call_args.args[1]
    assert key == objects.key and digest == objects.digest
    assert metadata.obj["kind"] == "trace" and metadata.obj["version"] == 1
    assert objects.blobs[ingestion._key(metadata.obj["sha256"])].startswith(b"<svg ")
    state[digest]["complete"] = True
    assert run() == 0
    state[digest]["complete"] = False
    objects.blobs[key] = b"stale bytes"
    assert run() == 0
    update.assert_called_once()
    assert len(objects.blobs) == 2
