"""Render inert Workshop diagrams in a bounded process without object-store access."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from io import BytesIO
from pathlib import Path
import os
import re
import struct
import subprocess
import sys

from .article_lifecycle_types import RETAINED_MEDIA_REPLAY_MAX_BYTES
from .svg_rasterization import MAX_INPUT_BYTES, _deny_fetch, _prepare_svg

MAX_VECTOR_BYTES = 4 << 20
_HEADER = struct.Struct(">BHH")


@dataclass(frozen=True)
class Diagram:
    kind: str
    width: int
    height: int
    svg: bytes


def render_diagram(raster: bytes, original: bytes = b"", *, timeout=6.0) -> Diagram | None:
    """Preserve the raster on unsupported content, renderer failure or timeout."""
    if (os.name != "posix" or timeout <= 0 or len(original) > MAX_INPUT_BYTES
            or not 0 < len(raster) <= RETAINED_MEDIA_REPLAY_MAX_BYTES):
        return None
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-m", "autodata_ingestion.diagram_render"],
            input=struct.pack(">I", len(raster)) + raster + original,
            env={"LANG": "C.UTF-8"}, cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(timeout, 6.0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode or not _HEADER.size < len(result.stdout) <= MAX_VECTOR_BYTES + _HEADER.size:
        return None
    geometry, width, height = _HEADER.unpack_from(result.stdout)
    return Diagram("geometry" if geometry else "trace", width, height, result.stdout[_HEADER.size:])


def _same_pixels(left, right):
    """Compare all four RGBA channels without comparing file metadata."""
    from PIL import ImageChops

    return left.size == right.size and ImageChops.difference(left, right).getbbox(alpha_only=False) is None


def _trace_matches(image, svg):
    """Repaint the emitted orthogonal contours, including holes and transparency.

    Use Cairo directly here. CairoSVG repeatedly slices the remaining path data,
    which is expensive on wiring sheets with many thousands of short segments.
    """
    import cairocffi as cairo
    from defusedxml.ElementTree import fromstring
    from PIL import Image

    from .diagram_trace import _clear_hidden_rgb

    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, *image.size)
    context = cairo.Context(surface)
    context.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
    needs_rounding = False
    for path in fromstring(svg):
        fill = path.attrib["fill"]
        opacity = float(path.get("fill-opacity", "1"))
        if fill.startswith("rgb("):
            channels = [float(value.removesuffix("%")) / 100 for value in fill[4:-1].split(",")]
            needs_rounding = True
        else:
            color = bytes.fromhex(fill[1:])
            channels = [value / 255 for value in color]
            if not needs_rounding and opacity < 1:
                alpha = round(opacity * 255)
                needs_rounding = any(channel * alpha % 255 for channel in color)
        context.set_source_rgba(*channels, opacity)
        commands = path.attrib["d"]
        relative = commands.startswith("m")
        move, across, down = ("m", "h", "v") if relative else ("M", "H", "V")
        start_x = start_y = 0
        for contour in commands.rstrip("Z").split("Z"):
            if not contour.startswith(move):
                return False
            start, *segments = contour[1:].split(across)
            x, y = map(int, start.split())
            if relative:
                x += start_x
                y += start_y
            start_x, start_y = x, y
            context.move_to(x, y)
            for segment in segments:
                horizontal, _, vertical = segment.partition(down)
                x = x + int(horizontal) if relative else int(horizontal)
                context.line_to(x, y)
                if vertical:
                    y = y + int(vertical) if relative else int(vertical)
                    context.line_to(x, y)
            context.close_path()
        context.fill()
    surface.flush()
    # Compare straight RGBA, so even a one-channel change at low opacity
    # cannot disappear when the source is rounded to premultiplied bytes.
    expected = image.convert("RGBA")
    _clear_hidden_rgb(expected)
    if needs_rounding:
        # Pillow truncates fractional channels when converting RGBa to RGBA.
        # Use the actual Cairo PNG output for inks that need rounding.
        png = BytesIO()
        surface.write_to_png(png)
        with Image.open(png) as rendered:
            return _same_pixels(rendered.convert("RGBA"), expected)
    mode = "BGRa" if sys.byteorder == "little" else "aRGB"
    rendered = Image.frombytes("RGBa", image.size, bytes(surface.get_data()), "raw", mode)
    return _same_pixels(rendered.convert("RGBA"), expected)


def _same_ink(image, proof):
    """Bound antialiasing differences after converting hinted glyphs to paths."""
    from PIL import Image

    if image.size != proof.size:
        return False

    # Proof against both light and dark paper. Antialiased edges can shift
    # within one pixel. Larger or missing strokes must retain the raster.
    def channels(background):
        paper = Image.new("RGBA", image.size, background)
        for source in (image, proof):
            yield Image.alpha_composite(paper, source).convert("RGB").split()

    if not _compare_channels(*channels("white")):
        return False
    # Opaque artwork has the same channels against either background.
    if all(source.getchannel("A").getextrema()[0] == 255 for source in (image, proof)):
        return True
    return _compare_channels(*channels("black"))


_STROKE_CONTRAST = 96


def _stroke_changed(error):
    """Reject one extreme error or three connected high-contrast errors."""
    from PIL import ImageFilter, ImageOps

    peak = error.getextrema()[1]
    if peak > 160:
        return True
    if peak < _STROKE_CONTRAST:
        return False
    mask = error.point([0] * _STROKE_CONTRAST + [1] * (256 - _STROKE_CONTRAST))
    # Count the eight neighbors of a marked pixel, including diagonal wires.
    # Weight the center so no unmarked pixel can reach the threshold.
    kernel = ImageFilter.Kernel((3, 3), (1, 1, 1, 1, 8, 1, 1, 1, 1), scale=1)
    marked = ImageOps.expand(mask.crop(mask.getbbox()), border=1)
    return marked.filter(kernel).getextrema()[1] >= 10


def _wire_gap_changed(left, right, changes, bounds):
    """Check one- and two-pixel breaks between straight, stationary wire segments."""
    def interrupted(pixels, x, y, dx, dy, span):
        # Require a flat run on both sides. A shifted wire or a glyph edge
        # usually has different shoulders and belongs to the normal ink test.
        level = pixels[x - dx, y - dy]
        for offset in (span, -2, span + 1, -3, span + 2):
            if pixels[x + offset * dx, y + offset * dy] != level:
                return None
        # Flat paper next to a shifted endpoint is not a conductor. Require
        # a visible edge across each shoulder, away from the junction.
        for offset in (-3, span + 2):
            px, py = x + offset * dx, y + offset * dy
            if (abs(pixels[px - 2 * dy, py - 2 * dx] - level) < _STROKE_CONTRAST
                    or abs(pixels[px + 2 * dy, py + 2 * dx] - level) < _STROKE_CONTRAST):
                return None
        return any(abs(pixels[x + i * dx, y + i * dy] - level) >= _STROKE_CONTRAST for i in range(span))

    original, exported, marked = left.load(), right.load(), changes.load()
    x0, y0, x1, _ = bounds
    for hit in re.finditer(b"\xff", changes.crop(bounds).tobytes()):
        row, column = divmod(hit.start(), x1 - x0)
        x, y = x0 + column, y0 + row
        if x < 2 or y < 2 or x + 2 >= left.width or y + 2 >= left.height:
            continue
        for dx, dy in ((1, 0), (0, 1)):
            if x < 3 * dx or y < 3 * dy or marked[x - dx, y - dy]:
                continue
            span = 2 if marked[x + dx, y + dy] else 1
            if x + (span + 2) * dx >= left.width or y + (span + 2) * dy >= left.height:
                continue
            if marked[x + span * dx, y + span * dy]:
                continue
            before = interrupted(original, x, y, dx, dy, span)
            if before is not None:
                after = interrupted(exported, x, y, dx, dy, span)
                if after is not None and before != after:
                    return True
    return False


def _edge_changed(left, right, difference):
    """Check for new or lost breaks even when both colors are still nearby."""
    from PIL import ImageChops, ImageFilter

    # Only examine large changes. Include both endpoints of each edge
    # and one extra pixel to allow the same displacement as the ink proof.
    changes = difference.point(lambda value: 255 if value >= _STROKE_CONTRAST else 0)
    bounds = changes.getbbox()
    if not bounds:
        return False
    x0, y0, x1, y1 = bounds
    x0, y0 = max(0, x0 - 2), max(0, y0 - 2)
    x1, y1 = min(left.width, x1 + 2), min(left.height, y1 + 2)
    # A few isolated antialiasing specks against plain paper have no
    # persistent stroke. The existing ink test checks whole missing wires.
    for channel in (left, right):
        low, high = channel.crop((x0, y0, x1, y1)).getextrema()
        if high - low < _STROKE_CONTRAST:
            return False
    # At a junction, nearby edges of a perpendicular branch can falsely
    # match both ends of the missing break in the neighborhood test below.
    if _wire_gap_changed(left, right, changes, bounds):
        return True
    # Compare adjacent pixels along each axis and both diagonals. A break
    # along a wire must match another edge in that direction, even though
    # the paper beside the wire has the same color as the break itself.
    for dx, dy in ((1, 0), (0, 1), (1, 1), (-1, 1)):
        if x1 - x0 <= abs(dx) or y1 - y0 <= dy:
            continue
        start = (x0 + max(0, -dx), y0, x1 - max(0, dx), y1 - dy)
        end = (start[0] + dx, y0 + dy, start[2] + dx, y1)
        original = ImageChops.difference(left.crop(start), left.crop(end))
        exported = ImageChops.difference(right.crop(start), right.crop(end))
        for first, second in ((original, exported), (exported, original)):
            # Hinted glyph edges may soften. Accept a nearby edge that
            # retains stroke contrast even when its exact level changes.
            nearby = second.filter(ImageFilter.MaxFilter(3))
            retained = nearby.point(lambda value: 255 if value >= _STROKE_CONTRAST else value)
            if ImageChops.subtract(first, retained).getextrema()[1] >= _STROKE_CONTRAST:
                return True
    return False


def _compare_channels(reference, rendered):
    from PIL import ImageChops, ImageFilter, ImageStat

    for left, right in zip(reference, rendered, strict=True):
        if left == right:
            continue
        difference = ImageChops.difference(left, right)
        mean = ImageStat.Stat(difference).mean[0]
        if mean > 6 or _edge_changed(left, right, difference):
            return False
        # The local errors can only be smaller than the direct difference.
        if mean <= 0.04 and not _stroke_changed(difference):
            continue
        for first, second in ((left, right), (right, left)):
            # A one-pixel dark wire always has bright neighbors. Checking
            # only the maximum would accept even a completely erased wire.
            excess = ImageChops.subtract(first, second.filter(ImageFilter.MaxFilter(3)))
            deficit = ImageChops.subtract(second.filter(ImageFilter.MinFilter(3)), first)
            error = ImageChops.lighter(excess, deficit)
            if ImageStat.Stat(error).mean[0] > 0.04 or _stroke_changed(error):
                return False
    return True


def _geometry(image, payload):
    import cairosvg
    from defusedxml.ElementTree import fromstring
    from PIL import Image

    width, height = image.size
    if cairosvg.__version__ != "2.9.1":
        return None
    options = dict(output_width=width, output_height=height, unsafe=False, url_fetcher=_deny_fetch)
    source = cairosvg.surface.PNGSurface.convert(bytestring=payload, **options)
    if not _same_pixels(Image.open(BytesIO(source)).convert("RGBA"), image):
        return None
    # Export the renderer's drawing operations, never provider XML or text.
    # Cairo's SVG backend defaults to fractional advances. Match the PNG
    # renderer's hinted metrics so labels stay over their terminals. These
    # defaults apply only in this one-render process, never to author overrides.
    surface = cairosvg.surface
    surface.TEXT_HINT_METRICS[None] = surface.cairo.HINT_METRICS_ON
    surface.TEXT_HINT_STYLE[None] = surface.cairo.HINT_STYLE_SLIGHT
    result = surface.SVGSurface.convert(bytestring=payload, **options)
    if not result or len(result) > MAX_VECTOR_BYTES:
        return None
    svg = result[result.index(b"<svg "):].strip()
    tree = fromstring(svg)
    if (tree.get("width"), tree.get("height"), tree.get("viewBox")) != (
            str(width), str(height), f"0 0 {width} {height}"):
        return None
    visible = False
    for node in tree.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag not in {"svg", "defs", "g", "path", "rect", "use"}:
            return None
        if tag == "use" and not re.fullmatch(r"#glyph-\d+-\d+", node.get("{http://www.w3.org/1999/xlink}href", "")):
            return None
        if tag in {"path", "rect", "use"}:
            visible = True
    if not visible:
        return None
    rendered = cairosvg.surface.PNGSurface.convert(bytestring=svg, **options)
    if _same_ink(image, Image.open(BytesIO(rendered)).convert("RGBA")):
        return svg
    return None


def _matches_placement(image, payload, embedded):
    """Confirm the SVG's clipping and scaling produced the captured PNG."""
    import cairosvg
    from PIL import Image

    from .svg_rasterization import _embedded_fetcher

    if cairosvg.__version__ != "2.9.1":
        return False
    rendered = cairosvg.surface.PNGSurface.convert(
        bytestring=payload, unsafe=False, url_fetcher=_embedded_fetcher(embedded),
        output_width=image.width, output_height=image.height,
    )
    with Image.open(BytesIO(rendered)) as reference:
        return _same_pixels(reference.convert("RGBA"), image)


def _render(raster, original):
    from PIL import Image
    from .diagram_trace import trace_diagram

    with Image.open(BytesIO(raster), formats=["PNG", "GIF", "WEBP", "JPEG"]) as source:
        width, height = source.size
        if (max(source.size) > 8192 or width * height > 16_000_000 or getattr(source, "is_animated", False)
                or source.getexif().get(274, 1) != 1 or source.info.get("icc_profile")):
            return None
        source_format = source.format
        direct_jpeg = not original and source_format == "JPEG" and source.mode == "RGB"
        image = source.convert("RGBA")
    embedded_raster = verify_placement = None
    if original:
        payload, svg_width, svg_height, embedded = _prepare_svg(original)
        if (svg_width, svg_height) == image.size:
            if not embedded:
                svg = _geometry(image, payload)
                if svg:
                    return Diagram("geometry", width, height, svg)
            elif source_format == "PNG" and len(embedded) == 1:
                embedded_raster = next(iter(embedded.values()))
                verify_placement = partial(_matches_placement, image, payload, embedded)
    svg = trace_diagram(image, source_format=source_format, embedded_png=embedded_raster,
                        verify_placement=verify_placement, direct_jpeg=direct_jpeg)
    if svg and _trace_matches(image, svg):
        return Diagram("trace", width, height, svg)
    return None


def _child():
    import resource
    import socket

    resource.setrlimit(resource.RLIMIT_AS, (640 << 20, 640 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    stream = sys.stdin.buffer
    length, = struct.unpack(">I", stream.read(4))
    if not 0 < length <= RETAINED_MEDIA_REPLAY_MAX_BYTES:
        return
    raster = stream.read(length)
    original = stream.read(MAX_INPUT_BYTES + 1)
    if original:
        import cairosvg  # Initialize urllib and its SSL socket subclass before denying network access.
    socket.socket = socket.create_connection = _deny_fetch
    result = _render(raster, original)
    if result:
        sys.stdout.buffer.write(_HEADER.pack(result.kind == "geometry", result.width, result.height))
        sys.stdout.buffer.write(result.svg)


if __name__ == "__main__":
    _child()
