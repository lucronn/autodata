"""Evidence checks for Workshop's optional geometry and raster projections."""

from hashlib import sha256
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageDraw

from autodata_ingestion import diagram_ingestion as ingestion
from autodata_ingestion.diagram_render import Diagram, _same_ink, _trace_matches, render_diagram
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


@pytest.mark.parametrize("background,ink,width", [
    ("white", "black", 1), ("white", "red", 2), ((0, 0, 0, 0), "black", 1),
])
def test_geometry_proof_rejects_missing_and_added_thin_wires(background, ink, width):
    blank = Image.new("RGBA", (300, 160), background)
    wire = blank.copy()
    ImageDraw.Draw(wire).line((10, 60, 290, 60), fill=ink, width=width)
    assert not _same_ink(wire, blank)
    assert not _same_ink(blank, wire)
    shifted = blank.copy()
    ImageDraw.Draw(shifted).line((10, 61, 290, 61), fill=ink, width=width)
    assert _same_ink(wire, shifted)


def test_crisp_wire_falls_back_to_exact_trace_when_export_washes_out_the_stroke():
    # The SVG backend drops crispEdges, turning the black conductor pale gray.
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480">
        <rect width="640" height="480" fill="white"/>
        <path shape-rendering="crispEdges" stroke="black" stroke-width="0.2" fill="none"
              d="M10 60.5H600"/></svg>"""
    raster = rasterize_svg(svg)
    result = render_diagram(raster, svg)
    assert result and result.kind == "trace"
    with Image.open(BytesIO(raster)) as expected:
        assert expected.convert("RGB").getpixel((50, 60)) == (0, 0, 0)
        assert _trace_matches(expected, result.svg)


def test_short_crisp_wire_keeps_its_contrast_next_to_a_terminal_label():
    # Cairo's geometry export drops crispEdges. A short wire can fade to
    # less than one quarter of its original contrast on a mostly blank sheet.
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="768" height="480">
        <rect width="768" height="480" fill="white"/>
        <text x="15" y="52" font-size="18">A6-18 Ground</text>
        <path shape-rendering="crispEdges" stroke="#666" stroke-width="0.2" fill="none" d="M10 60.5H90"/>
        <path stroke="#006a88" stroke-width="2" d="M90 60.5h30v43" fill="none"/></svg>"""
    raster = rasterize_svg(svg)
    result = render_diagram(raster, svg)
    assert result and result.kind == "trace"
    with Image.open(BytesIO(raster)) as expected:
        assert expected.convert("RGB").getpixel((32, 60)) == (102, 102, 102)
        assert _trace_matches(expected, result.svg)


def _crisp_wire(gap, bridge, color="black", *, branch=False, vertical=False):
    # Cairo drops crispEdges on export. The resulting faint stroke can
    # close an intentional break or turn a connected wire into a gap.
    path = f"M15 75.5H125M{125 + gap} 75.5H240" if bridge else "M15 75.5H240"
    ink = color if bridge else "white"
    if branch:
        # The break starts beside a branch, or straddles the crossing itself.
        x = 124 if gap == 1 else 125
        path += f"M{x}.5 40V110"
    width, height = (160, 300) if vertical else (300, 160)
    transform = 'transform="matrix(0 1 1 0 0 0)"' if vertical else ""
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">
        <rect width="{width}" height="{height}" fill="white"/>
        <g {transform}>
          <path d="{path}" stroke="{color}" fill="none"/>
          <path d="M125 75.5h{gap}" shape-rendering="crispEdges" stroke="{ink}"
                stroke-width="0.2" fill="none"/>
        </g></svg>""".encode()


@pytest.mark.parametrize("gap", [1, 2])
@pytest.mark.parametrize("bridge", [False, True])
@pytest.mark.parametrize("color, level", [("black", 0), ("#666", 102)])
def test_crisp_wire_keeps_a_short_break_or_bridge(gap, bridge, color, level):
    svg = _crisp_wire(gap, bridge, color)
    raster = rasterize_svg(svg)
    result = render_diagram(raster, svg)
    assert result and result.kind == "trace"
    with Image.open(BytesIO(raster)) as original:
        assert original.convert("L").getpixel((125, 75)) == (level if bridge else 255)
        assert _trace_matches(original, result.svg)


@pytest.mark.parametrize("gap, bridge", [(1, False), (2, False), (1, True)])
@pytest.mark.parametrize("vertical", [False, True])
def test_geometry_preserves_crisp_breaks_at_branch_edges(gap, bridge, vertical):
    svg = _crisp_wire(gap, bridge, branch=True, vertical=vertical)
    raster = rasterize_svg(svg)
    result = render_diagram(raster, svg)
    assert result and result.kind == "trace"
    with Image.open(BytesIO(raster)) as original:
        expected = original.convert("L")
        for x in range(125, 125 + gap):
            assert expected.getpixel((75, x) if vertical else (x, 75)) == (0 if bridge else 255)
        assert _trace_matches(original, result.svg)


@pytest.mark.parametrize("gap", [0, 1, 2])
def test_whole_junction_can_shift_one_pixel_with_its_break(gap):
    def drawing(dx, dy):
        image = Image.new("RGBA", (180, 120), "white")
        pen = ImageDraw.Draw(image)
        pen.line((20 + dx, 50 + dy, 160 + dx, 50 + dy), fill="black")
        pen.line((80 + dx, 20 + dy, 80 + dx, 90 + dy), fill="black")
        for offset in range(gap):
            image.putpixel((81 + dx + offset, 50 + dy), (255, 255, 255, 255))
        return image

    original = drawing(0, 0)
    for dx, dy in ((1, 0), (0, 1), (-1, 1)):
        assert _same_ink(original, drawing(dx, dy))


@pytest.mark.parametrize("step", [(1, 0), (0, 1), (1, 1), (-1, 1)])
def test_geometry_keeps_continuity_on_colored_wires(step):
    dx, dy = step
    wire = Image.new("RGBA", (160, 160), "white")
    pen = ImageDraw.Draw(wire)
    pen.line((80 - 60 * dx, 80 - 60 * dy, 80 + 60 * dx, 80 + 60 * dy), fill="red")
    broken = wire.copy()
    broken.putpixel((80, 80), (255, 255, 255, 255))
    assert not _same_ink(wire, broken)
    assert not _same_ink(broken, wire)


def test_geometry_allows_antialiasing_and_small_shifts_at_a_wire_crossing():
    def crossing(offset, color):
        sheet = Image.new("RGBA", (160, 160), "white")
        pen = ImageDraw.Draw(sheet)
        pen.line((20, 80 + offset, 140, 80 + offset), fill=color, width=3)
        pen.line((80 + offset, 20, 80 + offset, 140), fill="blue", width=2)
        return sheet

    assert _same_ink(crossing(0, "#cc1100"), crossing(1, "#cc1302"))


def test_geometry_distinguishes_isolated_edge_noise_from_a_faded_stroke():
    paper = Image.new("RGBA", (256, 160), "white")
    wire = paper.copy()
    for point in ((0, 0), (255, 159), (100, 90)):
        wire.putpixel(point, (120, 120, 120, 255))
    assert _same_ink(wire, paper)
    ImageDraw.Draw(wire).line((0, 0, 2, 2), fill=(120, 120, 120, 255))
    assert not _same_ink(wire, paper)
    assert not _same_ink(paper, wire)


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
    state = {objects.digest: {"vector": None, "media_type": "image/png"}}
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
    metadata, digest, key, previous, _ = update.call_args.args[1]
    assert previous is None
    assert key == objects.key and digest == objects.digest
    assert metadata.obj["kind"] == "trace" and metadata.obj["version"] == 1
    assert objects.blobs[ingestion._key(metadata.obj["sha256"])].startswith(b"<svg ")
    state[digest]["vector"] = metadata.obj
    assert run() == 0
    state[digest]["vector"] = None
    objects.blobs[key] = b"stale bytes"
    assert run() == 0
    update.assert_called_once()
    assert len(objects.blobs) == 2


def test_compacting_old_traces_rechecks_input_and_skips_identical_or_larger_output(monkeypatch):
    objects = MemoryObjects(wiring())
    trace = render_diagram(objects.blobs[objects.key])
    old = trace.svg.replace(b"</svg>", b" " * 8192 + b"</svg>")
    prior = {"version": 1, "kind": "trace", "width": 300, "height": 160, "sha256": sha256(old).hexdigest()}
    key = ingestion._key(prior["sha256"])
    objects.blobs[key] = old
    state = {objects.digest: {"vector": prior, "media_type": "image/png"}}
    repo = MagicMock()
    update = repo.connect.return_value.__enter__.return_value.execute
    update.return_value.rowcount = 1
    concurrent = True

    def eligible(conn, digests, *, lock=False):
        if lock and concurrent:
            return {objects.digest: {**state[objects.digest], "vector": None}}
        return state

    monkeypatch.setattr(ingestion, "_eligible", eligible)

    def run():
        return ingestion.enrich_diagrams(repo, objects, [objects.image], [objects.asset],
                                         stopped=lambda: False, compact_traces=True)

    assert run() == 0
    concurrent = False
    objects.blobs[key] = b"corrupt"
    assert run() == 0
    objects.blobs[key] = old
    update.assert_not_called()
    assert run() == 1
    metadata, _, _, previous, _ = update.call_args.args[1]
    assert previous.obj == prior
    assert metadata.obj["sha256"] == sha256(trace.svg).hexdigest()
    assert objects.blobs[key] == old
    state[objects.digest]["vector"] = metadata.obj
    assert run() == 0
    assert not ingestion._smaller_trace(objects, metadata.obj, Diagram("trace", 300, 160, old))
    update.assert_called_once()


@pytest.mark.parametrize("prior_check, expected_kind", [
    (None, "geometry"), (2, "geometry"), (2, "trace"), (3, "geometry"), (3, "trace"),
])
def test_old_geometry_gets_one_new_proof_with_the_original_parent_and_unchanged_pointer(
        monkeypatch, prior_check, expected_kind):
    native = b"""<svg xmlns="http://www.w3.org/2000/svg" width="300" height="160">
        <path d="M12 27H45V108" stroke="red" fill="none"/></svg>"""
    if expected_kind == "trace":
        native = _crisp_wire(2, bridge=False, branch=prior_check == 3)
    objects = MemoryObjects(rasterize_svg(native))
    parent = sha256(native).hexdigest()
    objects.blobs[ingestion._key(parent)] = native
    original = {"role": "asset_original", "sha256": parent, "media_type": "image/svg+xml",
                "object_key": ingestion._key(parent)}
    old = {"version": 1, "sha256": "a" * 64, "kind": "geometry", "width": 300, "height": 160}
    if prior_check is not None:
        old["ink_check"] = prior_check
    state = {
        objects.digest: {"vector": old, "media_type": "image/png"},
        parent: {"vector": None, "media_type": "image/svg+xml"},
    }
    repo = MagicMock()
    update = repo.connect.return_value.__enter__.return_value.execute
    update.return_value.rowcount = 1
    concurrent = True

    def eligible(conn, digests, *, lock=False):
        if lock and concurrent:
            return {**state, objects.digest: {**state[objects.digest], "vector": {**old, "ink_check": 4}}}
        return {digest: state[digest] for digest in digests}

    monkeypatch.setattr(ingestion, "_eligible", eligible)

    def run(provenance):
        return ingestion.enrich_diagrams(repo, objects, [objects.image], provenance, stopped=lambda: False)

    assert run([objects.asset]) == 0
    objects.asset["derived_from_sha256"] = parent
    assert run([objects.asset]) == 0
    assert run([objects.asset, original]) == 0
    update.assert_not_called()
    concurrent = False
    assert run([objects.asset, original]) == 1
    metadata, digest, _, previous, _ = update.call_args.args[1]
    assert previous.obj == old
    assert metadata.obj["kind"] == expected_kind
    if expected_kind == "geometry":
        assert metadata.obj["ink_check"] == 4
    else:
        assert "ink_check" not in metadata.obj
        with Image.open(BytesIO(objects.blobs[objects.key])) as raster:
            assert _trace_matches(raster, objects.blobs[ingestion._key(metadata.obj["sha256"])])
    render = MagicMock()
    monkeypatch.setattr(ingestion, "render_diagram", render)
    state[digest]["vector"] = metadata.obj
    assert run([objects.asset, original]) == 0
    state[digest]["vector"] = {**old, "ink_check": 5}
    assert run([objects.asset, original]) == 0
    render.assert_not_called()
    update.assert_called_once()


@pytest.mark.parametrize("expires_in_render", [False, True])
def test_capture_records_first_unfinished_diagram_only_at_deadline(monkeypatch, expires_in_render):
    first, second, photo = [MemoryObjects(data) for data in (b"one", b"two", b"three")]
    photo.asset["media_type"] = "image/jpeg"
    objects = [photo, first, second, first]
    clock = [0]
    attempted = []
    saved = MagicMock()
    repo = MagicMock()

    def derivative(store, approved, asset, deadline, **kwargs):
        attempted.append(asset["sha256"])
        if len(attempted) == 2:
            clock[0] = deadline
        return None

    monkeypatch.setattr(ingestion, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ingestion, "_eligible", lambda *args: {})
    monkeypatch.setattr(ingestion, "_derivative", derivative)
    monkeypatch.setattr(ingestion.diagram_queue, "advance", saved)
    assert ingestion.enrich_diagrams(
        repo, first, [o.image for o in objects], [o.asset for o in objects],
        stopped=lambda: False, budget=12 if expires_in_render else 0, source_revision_id="revision",
    ) == 0
    assert attempted == ([first.digest, second.digest] if expires_in_render else [])
    unfinished = second if expires_in_render else first
    saved.assert_called_once_with(repo.connect.return_value.__enter__.return_value,
                                  "revision", None, {"version": 1, "digest": unfinished.digest})


def test_deferred_diagrams_resume_one_at_a_time_and_recheck_rights(monkeypatch):
    drawing, photo = MemoryObjects(wiring()), MemoryObjects(b"photo")
    photo.asset["media_type"] = "image/jpeg"
    repo = MagicMock()
    conn = repo.connect.return_value.__enter__.return_value
    row = {
        "source_revision_id": "revision",
        "cursor": {"version": 1, "digest": drawing.digest},
        "source_images": [photo.image, drawing.image, drawing.image],
        "resource_manifest": [photo.asset, drawing.asset],
        "resource_provenance": [photo.asset, drawing.asset],
    }
    monkeypatch.setattr(ingestion.diagram_queue, "next_pending", lambda *args: row)
    allowed = MagicMock(side_effect=[True, False, True, True])
    monkeypatch.setattr(ingestion.diagram_queue, "allowed", allowed)
    saved = MagicMock(return_value=True)
    monkeypatch.setattr(ingestion.diagram_queue, "advance", saved)
    approved = {drawing.digest: {"media_type": "image/png", "vector": None}}
    monkeypatch.setattr(ingestion, "_eligible", lambda *args, **kwargs: approved)

    def resume():
        return ingestion.resume_diagram(repo, drawing, ["bankone"], stopped=lambda: False)

    assert resume()
    conn.execute.assert_not_called()
    next_cursor = {"version": 1, "digest": photo.digest}
    saved.assert_called_once_with(conn, "revision", row["cursor"], next_cursor)
    assert resume()
    conn.execute.assert_called_once()
    row["cursor"] = next_cursor
    allowed.side_effect = None
    allowed.return_value = True
    assert resume()
    saved.assert_called_with(conn, "revision", next_cursor, None)
    conn.execute.assert_called_once()


def test_deferred_diagram_cancellation_and_io_retry_are_bounded(monkeypatch):
    diagram = MemoryObjects(b"one")
    repo = MagicMock()
    conn = repo.connect.return_value.__enter__.return_value
    row = {
        "source_revision_id": "revision",
        "cursor": {"version": 1, "digest": diagram.digest},
        "source_images": [diagram.image],
        "resource_manifest": [diagram.asset],
        "resource_provenance": [diagram.asset],
    }
    monkeypatch.setattr(ingestion.diagram_queue, "next_pending", lambda *args: row)
    monkeypatch.setattr(ingestion.diagram_queue, "allowed", lambda *args: True)
    saved = MagicMock(return_value=True)
    monkeypatch.setattr(ingestion.diagram_queue, "advance", saved)
    monkeypatch.setattr(ingestion, "_eligible", lambda *args: {})

    def fail(*args):
        raise OSError("offline")

    monkeypatch.setattr(ingestion, "_derivative", fail)
    assert not ingestion.resume_diagram(repo, diagram, ["banktwo"], stopped=lambda: True)
    stopping = MagicMock(side_effect=[False, False, True])
    assert not ingestion.resume_diagram(repo, diagram, ["banktwo"], stopped=stopping)
    saved.assert_not_called()
    assert ingestion.resume_diagram(repo, diagram, ["banktwo"], stopped=lambda: False)
    retried = {**row["cursor"], "retried": True}
    saved.assert_called_once_with(conn, "revision", row["cursor"], retried)
    row["cursor"] = retried
    assert ingestion.resume_diagram(repo, diagram, ["banktwo"], stopped=lambda: False)
    saved.assert_called_with(conn, "revision", retried, None)
