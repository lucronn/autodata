"""Preserve sparse colored callouts in six-bit shaded parts drawings."""

import base64
from io import BytesIO

from PIL import Image, ImageDraw
import pytest

from autodata_ingestion import diagram_trace
from autodata_ingestion.diagram_render import _render, _trace_matches, render_diagram
from autodata_ingestion.svg_rasterization import rasterize_svg


def _png(image):
    output = BytesIO()
    # The archive has physical resolution metadata that rasterization drops.
    image.save(output, format="PNG", dpi=(144, 144))
    return output.getvalue()


def _parent(image, *, width=None):
    data = base64.b64encode(_png(image)).decode("ascii")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width or image.width}" height="{image.height}">'
        f'<image width="{image.width}" height="{image.height}" href="data:image/png;base64,{data}"/>'
        '</svg>'
    ).encode("ascii")


def _drawing(*, colored=True):
    image = Image.new("L", (256, 192), 48)
    pen = ImageDraw.Draw(image)
    for i in range(64):
        x = 12 + i % 8 * 29
        y = 12 + i // 8 * 21
        pen.rectangle((x, y, x + 28, y + 20), fill=i * 255 // 63)
    if not colored:
        return image
    palette = image.convert("RGB")
    pen = ImageDraw.Draw(palette)
    pen.line([(15, 44), (160, 44), (160, 128)], fill="#ce2400", width=2)
    pen.line([(161, 130), (161, 176)], fill="#164aaa", width=2)
    return palette.convert("P", palette=Image.Palette.ADAPTIVE, colors=66, dither=Image.Dither.NONE)


@pytest.mark.parametrize("colored", [True, False])
def test_shaded_svg_renders_as_exact_contours_only_with_verified_embedded_art(colored):
    source = _drawing(colored=colored)
    parent = _parent(source)
    raster = rasterize_svg(parent)
    with Image.open(BytesIO(raster)) as reader:
        assert reader.convert("RGBA").tobytes() == source.convert("RGBA").tobytes()
    assert _render(raster, b"") is None
    diagram = render_diagram(raster, parent)
    assert diagram is not None and diagram.kind == "trace"
    assert b"<image" not in diagram.svg and b"base64" not in diagram.svg
    assert _trace_matches(source, diagram.svg)
    changed = source.convert("RGB")
    changed.putpixel((80, 44), (67, 69, 71))
    assert not _trace_matches(changed, diagram.svg)
    assert _render(_png(changed), parent) is None
    assert _render(raster, _parent(source, width=257)) is None
    assert _render(raster, _parent(source.convert("RGB"))) is None


def _shaded_bands(rows):
    image = Image.new("P", (264, len(rows)))
    palette = [value for i in range(64) for value in [i * 255 // 63] * 3]
    image.putpalette(palette + [242, 67, 27])
    for y, color in enumerate(rows):
        image.paste(color, (0, y, image.width, y + 1))
    return image


def test_highlight_can_be_the_largest_solid_fill():
    # A colored component occupies 7% of the drawing. Individual gray fills
    # are all smaller, even though more than 90% of the drawing is grayscale.
    rows = [64] * 7 + [i for i in range(8) for _ in range(4)] + list(range(8, 64)) + [10] * 5
    image = _shaded_bands(rows)
    diagram = _render(_png(image), _parent(image))
    assert diagram is not None and diagram.kind == "trace"
    assert _trace_matches(image, diagram.svg)


def _nested_shades(extra_paper=0):
    rows = [63] * 18 + [24] * 12 + [32] * 6 + list(range(64)) + [63] * extra_paper
    image = _shaded_bands(rows)
    # Light inserts with colored callouts sit on the darker panel.
    for x in range(8, 128, 12):
        image.paste(32, (x, 19, x + 9, 29))
        image.paste(64, (x + 2, 21, x + 7, 27))
    # A paper gap splits the dark panel. Dark ink splits the light one.
    image.paste(63, (160, 18, 166, 30))
    image.paste(24, (200, 31, 212, 35))
    return image


def test_verified_shading_omits_hidden_contours_and_preserves_every_visible_pixel():
    image = _nested_shades()
    raster = _png(image)
    assert _render(raster, b"") is None
    diagram = render_diagram(raster, _parent(image))
    assert diagram is not None and diagram.kind == "trace"
    assert _trace_matches(image, diagram.svg)
    assert diagram.svg == diagram_trace.trace_diagram(image, source_format="PNG", embedded_png=raster)
    # Each insert and its callout save one hole in the layer underneath.
    assert diagram.svg.count(b"Z") == 109 - 2 * 10


def test_ordinary_opaque_artwork_keeps_its_original_contours_with_or_without_a_parent(monkeypatch):
    def unexpected_repaint(*args):
        pytest.fail("ordinary contours do not require a second SVG rasterization")

    monkeypatch.setattr("autodata_ingestion.diagram_render._matches_placement", unexpected_repaint)
    # With more than 25% paper this passes the ordinary flat-color gate.
    image = _nested_shades(extra_paper=16)
    raster = _png(image)
    diagram = _render(raster, b"")
    assert diagram is not None and diagram.svg.count(b"Z") == 109
    assert diagram == _render(raster, _parent(image))
    assert _trace_matches(image, diagram.svg)


def test_only_verified_shading_can_use_the_detailed_drawing_budget(monkeypatch):
    image = _nested_shades()
    parent = _parent(image)
    raster = _png(image)
    monkeypatch.setattr(diagram_trace, "_MAX_PNG_GIF_SPANS", 10)
    assert _render(raster, b"") is None
    diagram = _render(raster, parent)
    assert diagram and _trace_matches(image, diagram.svg)
    ordinary = _nested_shades(extra_paper=100)
    assert _render(_png(ordinary), _parent(ordinary)) is None


def test_compacting_shading_needs_the_approved_parent_and_smaller_trace():
    from hashlib import sha256
    from time import monotonic

    from autodata_ingestion import diagram_ingestion as ingestion
    from test_diagram_ingestion import MemoryObjects

    image = _nested_shades()
    objects = MemoryObjects(_png(image))
    source = _parent(image)
    parent = sha256(source).hexdigest()
    objects.asset["derived_from_sha256"] = parent
    objects.blobs[ingestion._key(parent)] = source
    rendered = _render(objects.blobs[objects.key], source)
    old = rendered.svg.replace(b"</svg>", b" " * 8192 + b"</svg>")
    vector = dict(version=1, kind="trace", width=image.width, height=image.height, sha256=sha256(old).hexdigest())
    objects.blobs[ingestion._key(vector["sha256"])] = old
    approved = {objects.digest: dict(vector=vector, media_type="image/png")}

    def compact():
        return ingestion._derivative(objects, approved, objects.asset, monotonic() + 6, compact_traces=True)

    assert compact() is None
    approved[parent] = dict(vector=None, media_type="image/svg+xml")
    inputs, candidate = compact()
    assert inputs == approved and candidate == rendered
    vector["sha256"] = sha256(candidate.svg).hexdigest()
    objects.blobs[ingestion._key(vector["sha256"])] = candidate.svg
    assert compact() is None


def test_nonmatching_grays_photo_gradients_and_transparency_keep_the_raster():
    image = _drawing(colored=False)
    off_grid = image.point([i + 1 if i == 48 else i for i in range(256)])
    gradient = Image.linear_gradient("L")
    framed = Image.new("L", (256, 192), 48)
    framed.paste(gradient.resize((232, 168)), (12, 12))
    tint = image.convert("P")
    tint.putpalette([c for i in range(256) for c in (i, i, 230)])
    for sample in (off_grid, gradient, framed, tint):
        assert _render(_png(sample), _parent(sample)) is None
    photo = BytesIO()
    image.save(photo, format="JPEG")
    assert diagram_trace.trace_diagram(image, source_format="PNG", embedded_png=photo.getvalue()) is None
    image.info["transparency"] = 255
    assert _render(_png(image), _parent(image)) is None


def test_framed_noise_with_the_same_six_bit_palette_keeps_the_raster():
    from random import Random

    random = Random(450)
    shades = [i * 255 // 63 for i in range(64)]
    # A gray border and noise concentrated in a handful of levels have the
    # same histogram signals as a drawing, without its areas of solid paint.
    values = random.choices(shades, weights=[12] * 8 + [1] * 56, k=232 * 168)
    image = Image.new("L", (256, 192), 48)
    image.paste(Image.frombytes("L", (232, 168), bytes(values)), (12, 12))
    assert _render(_png(image), _parent(image)) is None


@pytest.mark.parametrize("budget", ["_MAX_RUNS", "_MAX_SHADED_SPANS", "_MAX_BYTES"])
@pytest.mark.parametrize("drawing", [_drawing, _nested_shades])
def test_indexed_artwork_remains_inside_the_shaded_drawing_budget(monkeypatch, budget, drawing):
    source = drawing()
    monkeypatch.setattr(diagram_trace, budget, 10)
    assert _render(_png(source), _parent(source)) is None


def _scaled_panel(lines=True):
    source = Image.new("P", (384, 288))
    source.putpalette([value for i in range(64) for value in [i * 255 // 63] * 3] + [216, 11, 67])
    pen = ImageDraw.Draw(source)
    for row in range(8):
        for column in range(8):
            x, y = column * 48, row * 36
            pen.rectangle((x, y, x + 47, y + 35), fill=((column + row * 8) * 13) % 64)
    pen.rectangle((0, 0, 383, 26), fill=63)
    if lines:
        for offset in (32, 107, 191, 254):
            pen.line((offset, 0, offset, 287), fill=63, width=10)
            pen.line((0, offset, 383, offset), fill=63, width=10)
        for offset in (32, 107, 191, 254):
            pen.line((offset, 0, offset, 287), fill=0, width=3)
            pen.line((0, offset, 383, offset), fill=0, width=3)
        pen.line((12, 24, 360, 268), fill=64, width=4)
    return source


def _jpeg_sheet():
    from random import Random

    image = Image.new("RGB", (320, 240), "white")
    pen = ImageDraw.Draw(image)
    for offset in (16, 36, 198, 218):
        pen.line((offset, 1, offset, 238), fill="black", width=2)
        pen.line((1, offset, 318, offset), fill="black", width=2)
    image.paste(Image.frombytes("RGB", (120, 100), Random(51).randbytes(36000)), (64, 64))
    return image


def _embedded(image, *, jpeg=False, clip=0):
    data = BytesIO()
    image.save(data, format="JPEG" if jpeg else "PNG")
    width, height = image.size if jpeg else (258, 181)
    mime = "jpeg" if jpeg else "png"
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
        f'<image width="{width}" height="{height}" y="{-clip}" '
        f'href="data:image/{mime};base64,{base64.b64encode(data.getvalue()).decode()}"/>'
        '</svg>'
    ).encode("ascii")
    return rasterize_svg(svg), svg


@pytest.mark.parametrize("jpeg", [False, True])
def test_svg_resampling_preserves_every_channel_and_requires_the_exact_parent(jpeg):
    source = _jpeg_sheet() if jpeg else _scaled_panel()
    raster, parent = _embedded(source, jpeg=jpeg, clip=int(jpeg))
    captured = Image.open(BytesIO(raster)).convert("RGBA")
    assert captured.getchannel("A").histogram()[0] > 0
    assert _render(raster, b"") is None
    result = render_diagram(raster, parent)
    assert result is not None and result.kind == "trace"
    assert result.svg.count(b"<path") <= diagram_trace._MAX_COLORS
    assert b"<image" not in result.svg and b"base64" not in result.svg
    if jpeg:
        assert captured.getcolors(diagram_trace._MAX_COLORS) is None
        assert b'fill-opacity="0.05882353"' in result.svg
    assert _trace_matches(captured, result.svg)
    red, green, blue, alpha = captured.getpixel((100, 100))
    captured.putpixel((100, 100), (red ^ 1, green, blue, alpha))
    assert not _trace_matches(captured, result.svg)
    assert _render(_png(captured), parent) is None


def test_resampled_shading_needs_linework_and_an_indexed_source():
    for source in (_scaled_panel(lines=False), _scaled_panel().convert("RGB")):
        raster, parent = _embedded(source)
        assert _render(raster, parent) is None


def test_high_color_trace_rejects_partial_alpha_and_unruled_photos():
    from random import Random

    photo = Image.frombytes("RGB", (320, 240), Random(42).randbytes(320 * 240 * 3))
    unruled = Image.new("RGB", photo.size, "white")
    unruled.paste(photo.crop((0, 0, 128, 112)), (64, 64))
    for image, clip in ((_jpeg_sheet(), 0.5), (photo, 0), (unruled, 0)):
        raster, parent = _embedded(image, jpeg=True, clip=clip)
        assert Image.open(BytesIO(raster)).getcolors(diagram_trace._MAX_COLORS) is None
        assert _render(raster, parent) is None


def test_two_color_planes_share_the_run_span_path_and_byte_limits(monkeypatch):
    raster, parent = _embedded(_jpeg_sheet(), jpeg=True, clip=1)
    for budget in ("_MAX_RUNS", "_MAX_SHADED_SPANS", "_MAX_COLORS", "_MAX_BYTES"):
        with monkeypatch.context() as patch:
            patch.setattr(diagram_trace, budget, 200)
            assert _render(raster, parent) is None
