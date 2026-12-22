"""Lossless diagram contours, including single-pixel wiring details."""

from io import BytesIO
from random import Random
import re
from xml.etree import ElementTree

import cairosvg
from PIL import Image, ImageDraw, ImageOps, features
import pytest

from autodata_ingestion import diagram_trace
from autodata_ingestion.diagram_render import _trace_matches, render_diagram
from autodata_ingestion.diagram_trace import trace_diagram


def _command_count(svg, command):
    return sum(path.get("d").count(command) for path in ElementTree.fromstring(svg))


def _check_exact(image):
    svg = trace_diagram(image)
    assert svg == trace_diagram(image)
    assert svg.startswith(b'<svg xmlns="http://www.w3.org/2000/svg" ')
    root = ElementTree.fromstring(svg)
    assert root.attrib == {
        "width": str(image.width), "height": str(image.height), "viewBox": f"0 0 {image.width} {image.height}",
    }
    assert 1 <= len(root) <= diagram_trace._MAX_COLORS
    for path in root:
        assert path.tag == "{http://www.w3.org/2000/svg}path"
        if "fill-opacity" in path.attrib:
            assert re.fullmatch(r"0\.\d{8}", path.get("fill-opacity"))
        assert set(path.attrib) - {"fill-opacity"} == {"fill", "fill-rule", "d"}
        fill = path.get("fill")
        if fill.startswith("rgb("):
            assert "fill-opacity" in path.attrib and fill.endswith(")")
            channels = fill[4:-1].split(",")
            assert len(channels) == 3
            assert all(re.fullmatch(r"(?:0|[1-9][0-9]?)\.\d{8}%|100\.00000000%", value) for value in channels)
        else:
            assert re.fullmatch("#[a-f0-9]{6}", fill)
        assert path.get("fill-rule") == "evenodd"
        assert re.fullmatch(r"(m-?\d+ \d+h-?\d+(v-?\d+h-?\d+)+Z)+", path.get("d"))
    with Image.open(BytesIO(cairosvg.svg2png(bytestring=svg))) as rendered:
        assert rendered.size == image.size
        assert rendered.convert("RGBA").tobytes() == image.convert("RGBA").tobytes()
    return svg


def test_colored_wires_bridges_junctions_and_terminal_numbers():
    image = Image.new("RGB", (160, 110), "white")
    draw = ImageDraw.Draw(image)
    draw.fontmode = "1"
    draw.text((8, 4), "PCM  A-12   GND", fill="black")
    draw.rectangle((29, 22, 62, 42), outline="black")
    draw.ellipse((40, 27, 50, 37), outline="red")
    draw.line((45, 37, 45, 109), fill="red")
    draw.line((0, 61, 39, 61), fill="blue")
    draw.arc((39, 55, 51, 67), 180, 360, fill="blue")
    draw.line((51, 61, 159, 61), fill="blue")
    draw.line((116, 61, 116, 104), fill="blue")
    draw.ellipse((114, 59, 118, 63), fill="blue")
    draw.line((118, 67, 157, 95), fill="green")
    draw.point((12, 90), fill="black")
    draw.point((13, 91), fill="black")
    svg = _check_exact(image)
    assert svg.count(b"<path ") == 5
    assert _check_exact(image.convert("P", palette=Image.Palette.ADAPTIVE)) == svg


def test_single_component_with_holes_uses_contours_instead_of_scanline_tiles():
    image = Image.new("1", (256, 256), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((18, 18, 236, 236), outline="black", width=5)
    draw.rectangle((48, 48, 98, 98), fill="black")
    draw.rectangle((68, 68, 77, 77), fill="white")
    svg = _check_exact(image)
    assert _command_count(svg, "m") == 5
    assert _command_count(svg, "h") == 10
    assert len(svg) < 400


def test_grayscale_labels_and_diagonal_pixel_contacts():
    image = Image.new("L", (200, 60), 255)
    draw = ImageDraw.Draw(image)
    draw.text((3, 2), "Connector 4, terminal 8", fill=0)
    rng = Random(85)
    for y in range(24, 57):
        for x in range(1, 78):
            image.putpixel((x, y), rng.choice((0, 255)))
    assert len(image.getcolors()) > 2
    _check_exact(image)


@pytest.mark.parametrize(("size", "wire_count", "crossing"), [
    ((1613, 1800), 180, (0, 0, 1612, 1799)),
    # The diagonal misses the first and last sampling windows. Rows cost
    # 507,300 runs despite a 479,600 estimate, while columns need only 5,118.
    ((1600, 1600), 170, (0, 60, 1478, 1538)),
])
def test_ingestion_traces_parallel_wires_with_a_crossing(size, wire_count, crossing):
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    for index in range(wire_count):
        x = 5 + 8 * index
        draw.line((x, 10, x, image.height - 10), fill=("red", "blue", "green")[index % 3], width=2)
    draw.line(crossing, fill="black")

    output = BytesIO()
    image.save(output, format="PNG")
    diagram = render_diagram(output.getvalue())
    assert diagram and diagram.kind == "trace"
    assert (diagram.width, diagram.height) == image.size
    assert _trace_matches(image, diagram.svg)
    assert diagram.svg == trace_diagram(image)


def _diagonal_wires(count, height, *, monochrome):
    image = Image.new("L" if monochrome else "RGB", (count * 6 + height + 8, height), "white")
    draw = ImageDraw.Draw(image)
    for index in range(count):
        start = 4 + index * 6
        end = start + height - 1
        color = "black" if monochrome else ("#db4531", "#245aaf", "#303030")[index % 3]
        draw.polygon([(start, 0), (start + 2, 0), (end + 2, height - 1), (end, height - 1)], fill=color)
    return image


@pytest.mark.parametrize("format_name", ["PNG", "GIF"])
def test_dense_wiring_in_the_bounded_renderer_keeps_the_exact_lossless_span_limit(format_name):
    # Each three-pixel conductor shifts one pixel per row. Its two edges
    # plus the white background require 191 * 589 * 2 + 2 spans.
    image = _diagonal_wires(191, 589, monochrome=format_name == "GIF")
    output = BytesIO()
    image.save(output, format=format_name)
    diagram = render_diagram(output.getvalue())
    assert diagram and diagram.kind == "trace"
    assert _command_count(diagram.svg, "h") == 225_000
    assert _trace_matches(image, diagram.svg)

    # One extra terminal needs two more spans. Never publish a partial trace.
    ImageDraw.Draw(image).point((0, 0), fill="black")
    assert not _trace_matches(image, diagram.svg)
    output = BytesIO()
    image.save(output, format=format_name)
    assert render_diagram(output.getvalue()) is None


@pytest.mark.parametrize("format_name", ["JPEG", "WEBP"])
def test_only_png_and_gif_get_the_larger_contour_budget(format_name):
    if format_name == "WEBP" and not features.check("webp"):
        pytest.skip("Pillow built without WebP")
    image = _diagonal_wires(100, 510, monochrome=True)
    output = BytesIO()
    image.save(output, format=format_name, quality=100, lossless=True)
    assert render_diagram(output.getvalue()) is None

    # Prove that the same decoded pixels satisfy every other budget.
    with Image.open(BytesIO(output.getvalue())) as source:
        png = BytesIO()
        source.save(png, format="PNG")
        diagram = render_diagram(png.getvalue())
        assert diagram and 99_000 < _command_count(diagram.svg, "h") <= 225_000
        assert _trace_matches(source, diagram.svg)


def test_relative_contours_reset_on_close_and_match_the_absolute_trace():
    image = Image.new("RGB", (4100, 60), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((4030, 1, 4090, 20), outline="black")
    draw.point((19, 24), fill="black")
    draw.point((4002, 38), fill="red")
    svg = _check_exact(image)
    assert b"m-4012 22" in svg
    assert _trace_matches(image, svg)
    assert not _trace_matches(image, svg.replace(b"m-4012 22", b"m-4011 22"))
    absolute = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="4100" height="60">'
        b'<path fill="#ffffff" d="M0 0H4100V60H0Z"/>'
        b'<path fill="#000000" d="M4030 1H4091V21H4030ZM4031 2H4090V20H4031ZM19 24H20V25H19Z"/>'
        b'<path fill="#ff0000" d="M4002 38H4003V39H4002Z"/></svg>'
    )
    assert _trace_matches(image, absolute)


def test_ruled_harness_with_dense_terminal_labels_fits_the_compact_trace_budget(monkeypatch):
    image = Image.new("L", (1500, 900), "white")
    draw = ImageDraw.Draw(image)
    for y in (5, 845, 892):
        draw.line((5, y, 1495, y), fill=0)
    for x in (5, 1200, 1495):
        draw.line((x, 5, x, 892), fill=0)
    for y in range(100, 800, 2):
        for x in range(100, 800, 2):
            image.putpixel((x, y), (x + y) % 230)
    output = BytesIO()
    image.save(output, format="GIF")
    diagram = render_diagram(output.getvalue())
    assert diagram and diagram.kind == "trace"
    spans = _command_count(diagram.svg, "h")
    assert diagram_trace._MAX_PNG_GIF_SPANS < spans <= diagram_trace._MAX_RULED_SPANS
    assert len(diagram.svg) < 2 << 20
    assert _trace_matches(image, diagram.svg)

    # The same pattern with only parallel rails stays under the ordinary limit.
    no_crossings = image.copy()
    for x in (5, 1200, 1495):
        ImageDraw.Draw(no_crossings).line((x, 5, x, 892), fill=255)
    assert trace_diagram(no_crossings, source_format="GIF") is None
    assert trace_diagram(no_crossings.transpose(Image.Transpose.TRANSPOSE), source_format="GIF") is None
    assert trace_diagram(image, source_format="WEBP") is None
    monkeypatch.setattr(diagram_trace, "_MAX_RULED_SPANS", spans - 1)
    assert trace_diagram(image, source_format="PNG") is None
    monkeypatch.setattr(diagram_trace, "_MAX_INDEXED_GIF_SPANS", spans - 1)
    assert trace_diagram(image, source_format="GIF") is None


def _indexed_sheet(paper=(255, 255, 255)):
    image = Image.new("RGB", (192, 160), paper)
    draw = ImageDraw.Draw(image)
    for i, color in enumerate(("#a3cae4", "#f7dc96", "#ace2c4", "#ecbdd3")):
        x = 64 + 32 * i
        draw.rectangle((x, 0, x + 31, 159), fill=color)
    for x in (65, 128, 190):
        draw.line((x, 1, x, 158), fill="black")
    for y in (1, 80, 158):
        draw.line((65, y, 190, y), fill="black")
    # Model a full set of antialiased terminal label colors.
    for i in range(249):
        image.putpixel((68 + i % 25, 5 + i // 25), (i, 172, 203))
    image.putpixel((92, 14), (251, 253, 251))
    return image


@pytest.mark.parametrize("paper", [(255, 255, 255), (252, 254, 252)])
def test_indexed_gif_accepts_one_third_white_and_an_exact_256_color_palette(monkeypatch, paper):
    # Scale down the ordinary limits so this small sheet needs the larger GIF budget.
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 6)
    monkeypatch.setattr(diagram_trace, "_MAX_RULED_SPANS", 12)
    image = _indexed_sheet(paper)
    output = BytesIO()
    image.save(output, format="GIF")
    with Image.open(BytesIO(output.getvalue())) as gif:
        assert gif.mode == "P" and len(gif.getcolors()) == 256
        assert max(image.getcolors()) == (image.width * image.height // 3, paper)
        svg = trace_diagram(gif)
        assert svg and _trace_matches(image, svg)
    spans = _command_count(svg, "h")
    assert diagram_trace._MAX_INDEXED_GIF_SPANS == 525_000
    assert diagram_trace._MAX_RULED_SPANS < spans <= diagram_trace._MAX_INDEXED_GIF_SPANS
    monkeypatch.setattr(diagram_trace, "_MAX_INDEXED_GIF_SPANS", spans - 1)
    assert trace_diagram(image, source_format="GIF") is None


def test_indexed_sheet_allowance_requires_opaque_white_dominance_and_two_axes(monkeypatch):
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 6)
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", 6)
    image = _indexed_sheet()
    for source_format in ("PNG", "JPEG", "WEBP"):
        assert trace_diagram(image, source_format=source_format) is None

    # Each near miss violates just one entry condition.
    short = image.copy()
    # Two shades of white must not combine to reach one third.
    short.putpixel((0, 0), (251, 253, 251))
    tinted = image.copy()
    tinted.paste((239, 255, 255), (0, 0, 64, 160))
    blue = image.copy()
    blue.paste("#a3cae4", (129, 2, 190, 158))
    assert max(blue.getcolors())[0] > image.width * image.height // 3
    transparent = image.convert("RGBA")
    transparent.putpixel((68, 5), (0, 0, 0, 0))
    extra = image.copy()
    extra.putpixel((64, 0), (250, 172, 203))
    frame = image.copy()
    ImageDraw.Draw(frame).line((65, 80, 190, 80), fill="#a3cae4")
    for near_miss in (short, tinted, blue, transparent, extra, frame, frame.transpose(Image.Transpose.TRANSPOSE)):
        assert trace_diagram(near_miss, source_format="GIF") is None


def _dense_indexed_sheet(*, vertical=8, horizontal=8):
    # Keep all 256 inks. Extending the panels puts the single paper color
    # at exactly 64 of 200 columns, just under the ordinary one-third limit.
    image = ImageOps.expand(_indexed_sheet((240, 250, 255)), (0, 0, 8, 0), fill="#ecbdd3")
    draw = ImageDraw.Draw(image)
    for i in range(vertical - 3):
        x = 95 + 6 * i
        draw.line((x, 1, x, 158), fill="black")
    for i in range(horizontal - 3):
        y = 20 + 12 * i
        draw.line((65, y, 190, y), fill="black")
    return image


def _harness_panel(ink):
    image = Image.new("RGB", (256, 192), "white")
    draw = ImageDraw.Draw(image)
    for x in range(9, 240, 26):
        draw.line((x, 8, x, 181), fill=ink, width=2)
    for y in range(11, 181, 20):
        draw.line((10, y, 241, y), fill=ink)
        for x in range(18, 219, 26):
            draw.rectangle((x, y + 4, x + 12, y + 14), fill="#efbd80")
            draw.rectangle((x + 2, y + 6, x + 10, y + 10), fill="#4779c1")
    return image


def test_dense_harness_uses_a_bounded_run_allowance_only_for_opaque_indexed_panels(monkeypatch):
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 12)
    monkeypatch.setattr(diagram_trace, "_MAX_RUNS", 500)
    image = _harness_panel("black")
    output = BytesIO()
    image.save(output, format="GIF")
    with Image.open(BytesIO(output.getvalue())) as gif:
        svg = trace_diagram(gif)
        assert svg and _trace_matches(image, svg)
    # Single-ink contacts inside the panels must remain above their surrounding fills.
    changed = image.copy()
    changed.putpixel((20, 17), (255, 255, 255))
    assert not _trace_matches(changed, svg)
    assert trace_diagram(image, source_format="PNG") is None
    transparent = image.convert("RGBA")
    transparent.putpixel((20, 17), (0, 0, 0, 0))
    assert trace_diagram(transparent, source_format="GIF") is None
    with monkeypatch.context() as limit:
        limit.setattr(diagram_trace, "_MAX_HARNESS_PIXELS", image.width * image.height - 1)
        assert trace_diagram(image, source_format="GIF") is None
    monkeypatch.setattr(diagram_trace, "_MAX_DENSE_GIF_RUNS", 500)
    assert trace_diagram(image, source_format="GIF") is None


def test_gray_rails_on_indexed_paper_keep_the_ordinary_run_and_indexed_span_limits(monkeypatch):
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 12)
    image = _harness_panel("#808080")
    assert diagram_trace._ruled_bands(image) == 0
    svg = trace_diagram(image, source_format="GIF")
    assert svg and _trace_matches(image, svg)
    assert trace_diagram(image, source_format="PNG") is None
    assert trace_diagram(_harness_panel("#a0a0a0"), source_format="GIF") is None
    with monkeypatch.context() as limit:
        limit.setattr(diagram_trace, "_MAX_INDEXED_GIF_SPANS", _command_count(svg, "h") - 1)
        assert trace_diagram(image, source_format="GIF") is None
    monkeypatch.setattr(diagram_trace, "_MAX_RUNS", 500)
    assert trace_diagram(image, source_format="GIF") is None


def test_pale_harness_requires_six_strokes_per_axis_and_mostly_white_paper(monkeypatch):
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 12)
    sheet = Image.new("RGB", (400, 300), "white")
    draw = ImageDraw.Draw(sheet)
    for i in range(6):
        draw.line((10, 10 + 40 * i, 390, 10 + 40 * i), fill="#aaaaaa")
        draw.line((10 + 50 * i, 10, 10 + 50 * i, 290), fill="#aaaaaa")
    # A single pixel joins two colors. It must survive layered painting.
    draw.line((11, 11, 59, 11), fill="red")
    draw.point((60, 11), fill="blue")
    svg = trace_diagram(sheet, source_format="GIF")
    assert svg and _trace_matches(sheet, svg)
    missing = sheet.copy()
    missing.putpixel((60, 11), (255, 255, 255))
    assert not _trace_matches(missing, svg)
    assert trace_diagram(sheet, source_format="PNG") is None

    frame = sheet.copy()
    ImageDraw.Draw(frame).line((10, 210, 390, 210), fill="white")
    panel = sheet.copy()
    panel.paste("#e8e8e8", (265, 0, 400, 300))
    for rejected in (frame, frame.transpose(Image.Transpose.TRANSPOSE), panel):
        assert trace_diagram(rejected, source_format="GIF") is None
    with monkeypatch.context() as limits:
        limits.setattr(diagram_trace, "_MAX_RUNS", 10)
        assert trace_diagram(sheet, source_format="GIF") is None
        draw.line((310, 10, 310, 290), fill="#aaaaaa")
        draw.line((360, 10, 360, 290), fill="#aaaaaa")
        draw.line((10, 245, 390, 245), fill="#aaaaaa")
        draw.line((10, 285, 390, 285), fill="#aaaaaa")
        svg = trace_diagram(sheet, source_format="GIF")
        assert svg and _trace_matches(sheet, svg)
        limits.setattr(diagram_trace, "_MAX_DENSE_GIF_RUNS", 10)
        assert trace_diagram(sheet, source_format="GIF") is None


def test_dense_indexed_gif_accepts_eight_bands_per_axis_at_32_percent_paper(monkeypatch):
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 6)
    image = _dense_indexed_sheet()
    output = BytesIO()
    image.save(output, format="GIF")
    with Image.open(BytesIO(output.getvalue())) as gif:
        assert len(gif.getcolors()) == 256
        assert max(image.getcolors()) == (image.width * image.height * 8 // 25, (240, 250, 255))
        svg = trace_diagram(gif)
        assert svg and _trace_matches(image, svg)
    spans = _command_count(svg, "h")
    assert diagram_trace._MAX_DENSE_GIF_SPANS == 675_000
    monkeypatch.setattr(diagram_trace, "_MAX_DENSE_GIF_SPANS", spans)
    assert trace_diagram(image, source_format="GIF") == svg
    monkeypatch.setattr(diagram_trace, "_MAX_DENSE_GIF_SPANS", spans - 1)
    assert trace_diagram(image, source_format="GIF") is None


def test_dense_panel_requires_a_single_white_paper_and_eight_bands_on_each_axis(monkeypatch):
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 6)
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", 6)
    image = _dense_indexed_sheet()
    for source_format in ("PNG", "JPEG", "WEBP"):
        assert trace_diagram(image, source_format=source_format) is None

    short = image.copy()
    short.putpixel((0, 0), (251, 253, 251))
    transparent = image.convert("RGBA")
    transparent.putpixel((92, 14), (0, 0, 0, 0))
    extra = image.copy()
    extra.putpixel((64, 0), (250, 172, 203))
    tinted = image.copy()
    tinted.paste((239, 255, 255), (0, 0, 64, 160))
    for near_miss in (short, transparent, extra, tinted,
                      _dense_indexed_sheet(vertical=7), _dense_indexed_sheet(horizontal=7)):
        assert trace_diagram(near_miss, source_format="GIF") is None


@pytest.mark.parametrize("paper,height,margin", [
    ((0, 0, 0, 0), 1350, None), ("white", 878, None), ("white", 878, (150, 171)),
], ids=["clear", "bordered", "wide-margins"])
def test_transparent_terminal_sheet_keeps_its_original_ink_and_clear_edges(paper, height, margin):
    image = Image.new("RGBA", (1840, height), paper)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, image.width - 1, height - 1), outline=(0, 0, 0, 0))
    for x in range(10, 1828, 150):
        draw.line((x, 10, x, height - 8), fill="black", width=2)
    for y in range(10, height - 5, 36):
        draw.line((10, y, 1830, y), fill="black", width=2)
        for x in range(10, 1828, 150):
            draw.text((x + 4, y + 3), "C14  A-01  GND", font_size=15, fill="black")
            draw.ellipse((x + 5, y + 20, x + 16, y + 31), outline="black")
            draw.line((x + 16, y + 25, x + 140, y + 25), fill="blue")
    if margin:
        image = ImageOps.expand(image, margin, fill=(0, 0, 0, 0))
    output = BytesIO()
    image.save(output, format="PNG")
    diagram = render_diagram(output.getvalue())
    assert diagram and diagram.kind == "trace"
    spans = _command_count(diagram.svg, "h")
    assert diagram_trace._MAX_PNG_GIF_SPANS < spans <= diagram_trace._MAX_RULED_SPANS
    if paper != "white":
        assert b"fill-opacity=" in diagram.svg
    assert _trace_matches(image, diagram.svg)


@pytest.mark.parametrize("format_name", ["PNG", "GIF"])
@pytest.mark.parametrize("clear_width", [40, 80])
def test_mixed_sheet_counts_clear_pixels_and_one_paper_color(monkeypatch, format_name, clear_width):
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 6)
    image = Image.new("RGBA", (200, 160))
    draw = ImageDraw.Draw(image)
    draw.rectangle((clear_width, 0, 119, 159), fill="white")
    draw.rectangle((120, 0, 199, 159), fill="#a3cae4")
    for x in (121, 160, 198):
        draw.line((x, 1, x, 158), fill="black")
    for y in (1, 80, 158):
        draw.line((121, y, 198, y), fill="black")

    # Exactly 60% clear or white, with neither color alone covering 60%.
    svg = trace_diagram(image, source_format=format_name)
    assert svg and _trace_matches(image, svg)
    # A second near-white shade or translucent ink cannot complete the sheet.
    for color in ((250, 250, 250, 255), (255, 255, 255, 128)):
        image.putpixel((119, 0), color)
        assert trace_diagram(image, source_format=format_name) is None


@pytest.mark.parametrize("format_name", ["PNG", "GIF"])
@pytest.mark.parametrize("paper", [(255, 255, 255, 0), "white"])
def test_transparent_frame_requires_a_visible_third_rail_on_both_axes(monkeypatch, format_name, paper):
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", 6)
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 6)
    image = Image.new("RGBA", (192, 160), paper)
    image.putpixel((0, 0), (255, 255, 255, 0))
    draw = ImageDraw.Draw(image)
    draw.rectangle((4, 4, 187, 155), outline="black", width=2)
    draw.line((96, 4, 96, 155), fill="black")
    # The horizontal stroke is dark only when its transparency is ignored.
    draw.line((4, 80, 187, 80), fill=(0, 0, 0, 64))
    assert trace_diagram(image, source_format=format_name) is None
    draw.line((4, 80, 187, 80), fill="black")
    assert trace_diagram(image, source_format=format_name) is not None
    assert trace_diagram(image, source_format="JPEG") is None
    assert trace_diagram(image, source_format="WEBP") is None


def test_frame_around_a_photo_does_not_unlock_the_ruled_sheet_budget():
    image = Image.new("L", (1200, 900), "white")
    photo = Image.frombytes("L", (360, 270), Random(79).randbytes(360 * 270))
    image.paste(photo, (400, 320))
    ImageDraw.Draw(image).rectangle((4, 4, 1195, 895), outline=0, width=2)
    output = BytesIO()
    image.save(output, format="JPEG")
    with Image.open(BytesIO(output.getvalue())) as decoded:
        assert not diagram_trace._ruled_bands(decoded)
    assert render_diagram(output.getvalue()) is None


def test_ruled_jpeg_still_requires_pixel_exact_ink_and_separated_lines():
    image = Image.new("L", (1200, 400), "white")
    draw = ImageDraw.Draw(image)
    for x in range(12, 1200, 180):
        draw.line((x, 2, x, 397), fill=0)
    for y in range(2, 400, 32):
        draw.line((12, y, 1092, y), fill=0)
        for x in range(15, 1090, 180):
            draw.text((x, y + 3), "X4-A  05  GND", font_size=17, fill=0)
    output = BytesIO()
    image.save(output, format="JPEG", quality=92)
    diagram = render_diagram(output.getvalue())
    assert diagram and _command_count(diagram.svg, "h") > diagram_trace._MAX_SPANS
    with Image.open(BytesIO(output.getvalue())) as decoded:
        assert _trace_matches(decoded, diagram.svg)
        decoded.putpixel((12, 117), 255)
        assert not _trace_matches(decoded, diagram.svg)
    block = Image.new("L", (1024, 512), "white")
    ImageDraw.Draw(block).rectangle((10, 10, 280, 180), fill=0)
    assert not diagram_trace._ruled_bands(block)


def _color_wire_jpeg(*, varied):
    image = Image.new("RGB", (420, 320), "white")
    draw = ImageDraw.Draw(image)
    inks = ("red", "navy", "green", "purple", "orange")
    for x in range(12, 420, 96):
        draw.line((x, 18, x, 302), fill="black", width=2)
    for y in range(10, 320, 32):
        draw.line((5, y, 415, y), fill="black", width=2)
        for x in range(17, 345, 96):
            color = inks[(x // 96 + y // 32) % len(inks)]
            if varied:
                color = ((5 * x + 3 * y) % 248, (2 * x + 7 * y) % 230, (x + 9 * y) % 250)
            draw.text((x, y + 5), "X4-A  05", fill=color, font_size=14)
            draw.line((x, y + 23, x + 70, y + 23), fill=color, width=2)
    data = BytesIO()
    image.save(data, "JPEG", quality=90)
    return data.getvalue()


@pytest.mark.parametrize("varied", [False, True])
def test_direct_color_jpeg_preserves_every_wire_and_compression_shade(varied):
    data = _color_wire_jpeg(varied=varied)
    image = Image.open(BytesIO(data)).convert("RGBA")
    assert (image.getcolors(diagram_trace._MAX_COLORS) is None) == varied
    diagram = render_diagram(data)
    assert diagram and diagram.kind == "trace"
    assert diagram.svg.count(b"<path") <= diagram_trace._MAX_COLORS
    assert b"<image" not in diagram.svg and b"base64" not in diagram.svg
    if varied:
        assert b'fill-opacity="0.05882353"' in diagram.svg
    else:
        assert diagram_trace._MAX_SPANS < _command_count(diagram.svg, "h") <= diagram_trace._MAX_RULED_SPANS
    assert _trace_matches(image, diagram.svg)
    red, green, blue, alpha = image.getpixel((12, 117))
    image.putpixel((12, 117), (red ^ 1, green, blue, alpha))
    assert not _trace_matches(image, diagram.svg)
    # A parented capture must still prove its placement.
    parent = b'<svg xmlns="http://www.w3.org/2000/svg" width="420" height="320"/>'
    assert render_diagram(data, parent) is None


def test_direct_jpeg_rejects_a_framed_photo_even_with_a_second_border():
    image = Image.new("RGB", (420, 320), "white")
    image.paste(Image.frombytes("RGB", (140, 120), Random(51).randbytes(140 * 120 * 3)), (120, 90))
    for inset in (12, 40):
        ImageDraw.Draw(image).rectangle((inset, inset, 420 - inset, 320 - inset), outline="black", width=2)
    data = BytesIO()
    image.save(data, "JPEG", quality=90)
    decoded = Image.open(BytesIO(data.getvalue()))
    assert decoded.getcolors(diagram_trace._MAX_COLORS) is None
    assert diagram_trace._ruled_bands(decoded, limit=5) == 4
    assert render_diagram(data.getvalue()) is None


def test_column_scan_keeps_transparent_contours_and_the_same_run_budget(monkeypatch):
    image = Image.new("RGBA", (129, 173))
    draw = ImageDraw.Draw(image)
    for x in range(0, image.width, 4):
        draw.line((x, 0, x, 172), fill="blue")
    draw.line((0, 0, 128, 172), fill="black")
    draw.rectangle((28, 68, 38, 77), outline="red")
    expected = _check_exact(image)

    # Every column differs, with a single crossing splitting most into three runs.
    monkeypatch.setattr(diagram_trace, "_MAX_RUNS", 430)
    assert trace_diagram(image) == expected
    image.putpixel((1, 0), (80, 20, 30, 0))
    assert trace_diagram(image) == expected
    monkeypatch.setattr(diagram_trace, "_MAX_RUNS", 128)
    assert trace_diagram(image) is None


def _checkerboard(side):
    row = b"\x00\xff" * (side // 2)
    return Image.frombytes("L", (side, side), (row + row[::-1]) * (side // 2))


def test_ingestion_traces_dense_diagonal_contacts_without_losing_single_pixels():
    # Outlining each dark pixel separately would need 147,456 horizontal edges.
    image = _checkerboard(384)
    output = BytesIO()
    image.save(output, format="PNG")
    diagram = render_diagram(output.getvalue())
    assert diagram and diagram.kind == "trace"
    assert diagram.svg == _check_exact(image)
    assert _command_count(diagram.svg, "h") == 2 * image.width - 1 + 2
    image.putpixel((128, 128), 255)
    assert not _trace_matches(image, diagram.svg)


@pytest.mark.parametrize("opaque", [True, False])
def test_multicolor_contours_share_the_exact_edge_and_byte_budgets(monkeypatch, opaque):
    image = Image.new("RGBA", (128, 128), "white" if opaque else (0, 0, 0, 0))
    tile = _checkerboard(8)
    for index in range(255):
        origin = (8 * (index % 16), 8 * (index // 16))
        image.paste((index, 0, 210, 255), origin, tile)

    svg = _check_exact(image)
    # Each color has its own crossings. A painted base contributes two more edges.
    spans = 255 * (2 * tile.width - 1) + (2 if opaque else 0)
    assert _command_count(svg, "h") == spans
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", spans)
    monkeypatch.setattr(diagram_trace, "_MAX_BYTES", len(svg))
    assert trace_diagram(image) == svg
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", spans - 1)
    assert trace_diagram(image) is None
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", spans)
    monkeypatch.setattr(diagram_trace, "_MAX_BYTES", len(svg) - 1)
    assert trace_diagram(image) is None


def test_translucent_wires_roundtrip_through_the_cairo_png_encoder():
    image = Image.new("RGBA", (96, 48))
    draw = ImageDraw.Draw(image)
    draw.line((1, 16, 94, 16), fill=(2, 64, 128, 128))
    draw.line((12, 2, 12, 46), fill=(128, 0, 255, 2))
    svg = _check_exact(image)
    assert b'fill="#024080"' in svg and b'fill="#8000ff"' in svg
    data = BytesIO()
    image.save(data, format="PNG")
    result = render_diagram(data.getvalue())
    assert result and result.kind == "trace" and result.svg == svg
    assert _trace_matches(image, svg)

    # The same premultiplied byte truncates to 127 in Pillow yet rounds to
    # 128 in the source renderer. The altered pixel must still fail proof.
    image.putpixel((12, 8), (127, 0, 255, 2))
    assert not _trace_matches(image, svg)
    assert trace_diagram(image) is None


@pytest.mark.parametrize("ink,expected_hex,percentage", [
    ((36, 0, 255, 7), b"#2400ff", b"rgb(14.28571429%,0.00000000%,100.00000000%)"),
    ((247, 128, 255, 180), b"#f780ff", b"rgb(96.66666667%,50.00000000%,100.00000000%)"),
])
def test_percentage_fill_only_for_ink_that_hex_would_change(ink, expected_hex, percentage):
    image = Image.new("RGBA", (96, 48))
    draw = ImageDraw.Draw(image)
    draw.line((2, 6, 93, 6), fill=ink)
    draw.line((2, 9, 93, 9), fill=(128, 0, 255, 2))
    draw.line((2, 12, 93, 12), fill="black")
    svg = _check_exact(image)
    assert svg.count(b'rgb(') == 1 and percentage in svg
    assert b'fill="#8000ff"' in svg and b'fill="#000000"' in svg
    assert _trace_matches(image, svg)
    assert not _trace_matches(image, svg.replace(percentage, expected_hex))
    data = BytesIO()
    image.save(data, format="PNG")
    result = render_diagram(data.getvalue())
    assert result and result.kind == "trace" and result.svg == svg
    image.putpixel((30, 6), (1, 2, 3, 128))
    assert trace_diagram(image) is None


def test_fractional_alpha_must_preserve_the_straight_color_channels():
    image = Image.new("RGBA", (96, 48))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 95, 47), outline="blue")
    draw.line((1, 16, 94, 16), fill="black")
    _check_exact(image)
    image.putpixel((44, 17), (1, 2, 3, 128))
    assert trace_diagram(image) is None


@pytest.mark.parametrize("background", ["white", (255, 255, 255, 204)])
def test_translucent_ink_uses_its_own_pixels_even_without_clear_holes(background):
    image = Image.new("RGBA", (96, 48), background)
    ImageDraw.Draw(image).line((2, 16, 94, 16), fill=(0, 0, 255, 73))
    svg = _check_exact(image)
    assert b'fill-opacity=' in svg
    assert _trace_matches(image, svg)


def test_invisible_colors_do_not_split_the_background_or_consume_run_budget(monkeypatch):
    clean = Image.new("RGBA", (96, 160))
    ImageDraw.Draw(clean).line((10, 4, 10, 150), fill="blue")
    expected = _check_exact(clean)
    noisy = clean.copy()
    for y in range(noisy.height):
        for x in range(noisy.width):
            if not clean.getpixel((x, y))[3]:
                noisy.putpixel((x, y), ((x + y) % 8, 32, 0, 0))

    monkeypatch.setattr(diagram_trace, "_MAX_RUNS", 10)
    assert trace_diagram(noisy) == expected
    assert noisy.getpixel((1, 0)) == (1, 32, 0, 0)
    noisy.putpixel((10, 1), (0, 0, 254, 128))
    assert trace_diagram(noisy) is None


def test_exact_trace_palette_limit_matches_the_api_path_budget():
    image = Image.new("RGB", (128, 96), "white")
    for i in range(8191):
        image.putpixel((i % 128, i // 128), (i // 256, i % 256, 0))
    assert _check_exact(image).count(b"<path ") == 8192
    # Same palette and geometry, but the dominant background drops below 25%.
    assert trace_diagram(image.crop((0, 0, 128, 80))) is None
    image.putpixel((127, 63), (31, 255, 0))
    assert trace_diagram(image) is None


@pytest.mark.parametrize("transparent", [False, True])
def test_antialiased_harness_preserves_labels_pins_and_wires(transparent):
    colors = ("#2032ef", "#9d322c", "#ac6707", "#216752", "#47126a", "#8a5c1a", "#0798ca", "#ef2034",
              "#071b20", "#132a3f", "#c91c56", "#9de161", "#b01bf1", "#235d90", "#ff0e6a", "#5f042c")
    if transparent:
        colors = ("blue", "red", "black")
    image = Image.new("RGBA" if transparent else "RGB", (640, 40 * len(colors) + 12), 0 if transparent else "white")
    draw = ImageDraw.Draw(image)
    for x in (6, 521):
        draw.rectangle((x, 5, x + 112, image.height - 6), outline="black", width=2)
    for pin, color in enumerate(colors, 1):
        y = pin * 40 - 14
        draw.text((16, y), f"A-{pin:02}", font_size=24, anchor="lm", fill=color)
        draw.text((624, y), f"B-{pin:02}", font_size=24, anchor="rm", fill=color)
        for x in (96, 543):
            draw.ellipse((x - 8, y - 8, x + 8, y + 8), outline=color, width=2)
        draw.line((104, y, 535, y), fill=color, width=2)

    output = BytesIO()
    image.save(output, format="PNG")
    diagram = render_diagram(output.getvalue())
    assert diagram and diagram.kind == "trace"
    assert diagram.svg == _check_exact(image)
    if transparent:
        assert b"fill-opacity=" in diagram.svg
    else:
        assert diagram.svg.count(b"<path ") > 1024
        assert b"fill-opacity=" not in diagram.svg
    image.putpixel((314, 26), (0, 0, 0, 0) if transparent else (255, 255, 255))
    assert not _trace_matches(image, diagram.svg)


def test_trace_proof_preserves_all_alpha_levels_and_rejects_low_opacity_color_changes():
    image = Image.new("RGBA", (256, 4))
    for alpha in range(1, 256):
        image.putpixel((alpha, 1), (255, 0, 0, alpha))
    svg = _check_exact(image)
    assert svg.count(b"fill-opacity=") == 254
    assert _trace_matches(image, svg)
    assert not _trace_matches(image, svg.replace(b"0.00392157", b"0.00784314"))
    image.putpixel((1, 1), (254, 0, 0, 1))
    assert not _trace_matches(image, svg)
    assert trace_diagram(image) is None


def test_visible_color_budget_applies_across_scanline_bands(monkeypatch):
    image = Image.new("RGBA", (128, 128))
    image.putpixel((1, 1), (255, 0, 0, 255))
    image.putpixel((1, 100), (0, 0, 255, 255))
    image.putpixel((1, 101), (0, 255, 0, 255))
    monkeypatch.setattr(diagram_trace, "_MAX_COLORS", 3)
    assert trace_diagram(image) is None


def test_skip_blank_low_contrast_photographic_and_oversize_inputs():
    assert trace_diagram(Image.new("RGB", (120, 90), "white")) is None
    faint = Image.new("L", (75, 75), 215)
    ImageDraw.Draw(faint).rectangle((1, 1, 74, 74), outline=190)
    assert trace_diagram(faint) is None
    assert trace_diagram(Image.linear_gradient("L")) is None
    photo = Image.frombytes("RGB", (200, 200), Random(19).randbytes(120_000))
    assert trace_diagram(photo) is None
    long_line = Image.new("L", (8_193, 2), 255)
    long_line.putpixel((0, 0), 0)
    assert trace_diagram(long_line) is None


@pytest.mark.parametrize("budget", ["_MAX_RUNS", "_MAX_SPANS", "_MAX_BYTES", "_MAX_PIXELS"])
def test_skip_the_entire_diagram_when_over_budget(monkeypatch, budget):
    image = Image.new("RGB", (160, 160), "white")
    ImageDraw.Draw(image).line((0, 0, 159, 159), fill="black")
    monkeypatch.setattr(diagram_trace, budget, 10)
    assert trace_diagram(image) is None
