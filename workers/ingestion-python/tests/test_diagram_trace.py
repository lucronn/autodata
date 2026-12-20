"""Lossless diagram contours, including single-pixel wiring details."""

from io import BytesIO
from random import Random
import re
from xml.etree import ElementTree

import cairosvg
from PIL import Image, ImageDraw
import pytest

from autodata_ingestion import diagram_trace
from autodata_ingestion.diagram_render import _trace_matches, render_diagram
from autodata_ingestion.diagram_trace import trace_diagram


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
        assert set(path.attrib) == {"fill", "fill-rule", "d"}
        assert re.fullmatch("#[a-f0-9]{6}", path.get("fill"))
        assert path.get("fill-rule") == "evenodd"
        assert re.fullmatch(r"(M\d+ \d+H\d+(V\d+H\d+)+Z)+", path.get("d"))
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
    assert svg.count(b"M") == 5
    assert svg.count(b"H") == 10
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


def test_ingestion_traces_parallel_wires_with_a_crossing_on_a_non_square_sheet():
    # More than 1,500 distinct rows cross 180 wires and their intervening
    # spaces. A row scan alone exceeds 500,000 runs even for these simple paths.
    image = Image.new("RGB", (1613, 1800), "white")
    draw = ImageDraw.Draw(image)
    for index in range(180):
        x = 5 + 8 * index
        draw.line((x, 10, x, 1790), fill=("red", "blue", "green")[index % 3], width=2)
    draw.line((0, 0, 1612, 1799), fill="black")

    output = BytesIO()
    image.save(output, format="PNG")
    diagram = render_diagram(output.getvalue())
    assert diagram and diagram.kind == "trace"
    assert (diagram.width, diagram.height) == image.size
    assert _trace_matches(image, diagram.svg)
    assert diagram.svg == trace_diagram(image)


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
    assert diagram.svg.count(b"H") == 2 * image.width - 1 + 2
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
    assert svg.count(b"H") == spans
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", spans)
    monkeypatch.setattr(diagram_trace, "_MAX_BYTES", len(svg))
    assert trace_diagram(image) == svg
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", spans - 1)
    assert trace_diagram(image) is None
    monkeypatch.setattr(diagram_trace, "_MAX_SPANS", spans)
    monkeypatch.setattr(diagram_trace, "_MAX_BYTES", len(svg) - 1)
    assert trace_diagram(image) is None


def test_binary_alpha_keeps_transparent_holes_clear():
    image = Image.new("RGBA", (96, 48))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 95, 47), outline="blue")
    draw.line((1, 16, 94, 16), fill="black")
    _check_exact(image)
    image.putpixel((44, 17), (1, 2, 3, 128))
    assert trace_diagram(image) is None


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
    noisy.putpixel((10, 1), (0, 0, 255, 128))
    assert trace_diagram(noisy) is None


def test_exact_trace_palette_limit_matches_the_api_path_budget():
    image = Image.new("RGB", (64, 64), "white")
    for i in range(1023):
        image.putpixel((i % 64, i // 64), (i // 256, i % 256, 0))
    assert _check_exact(image).count(b"<path ") == 1024
    image.putpixel((63, 15), (3, 255, 0))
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
