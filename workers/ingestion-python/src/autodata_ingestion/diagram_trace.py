"""Trace exact pixel boundaries of flat-color Workshop diagrams."""

from __future__ import annotations

from collections import defaultdict
from io import BytesIO
import re

from PIL import Image


_MAX_SIDE = 8_192
_MAX_PIXELS = 16_000_000
# Antialiased pin labels can add a full ramp per wire color. The API
# accepts one trace path per color up to diagramMaxTracePaths.
_MAX_COLORS = 8_192
_MAX_RUNS = 500_000
_MAX_DENSE_GIF_RUNS = 675_000
_MAX_HARNESS_PIXELS = 2_000_000
_MAX_PALE_GRID_PIXELS = 4_000_000
_MAX_SPANS = 99_000
_MAX_PNG_GIF_SPANS = 225_000
_MAX_SHADED_SPANS = 300_000
_MAX_RULED_SPANS = 330_000
_MAX_INDEXED_GIF_SPANS = 525_000
_MAX_DENSE_GIF_SPANS = 675_000
_MAX_BYTES = 4 * 1024 * 1024
_PIXEL_RUN = re.compile(rb"(.{4})\1*", re.DOTALL)


def _path(vertices):
    """Pair corners in original (row, column) order for a stable even-odd path."""
    # Consecutive corners in a row form horizontal edges. Pair consecutive
    # corners in each column too, so every vertex has exactly two neighbors.
    vertical = []
    open_ends = {}
    for index, (_, column) in enumerate(vertices):
        above = open_ends.pop(column, None)
        vertical.append(above)
        if above is None:
            open_ends[column] = index
        else:
            vertical[above] = index
    if open_ends:
        return None

    # Closing a subpath returns to its start. Relative moves keep repeated
    # one-pixel details compact even thousands of pixels from the origin.
    commands = []
    start_x = start_y = 0
    for first in range(0, len(vertices), 2):
        if vertical[first] is None:
            continue
        y, x = vertices[first]
        commands.append(f"m{x - start_x} {y - start_y}")
        start_x, start_y = x, y
        index = first
        while True:
            # The other end of a horizontal edge is its even/odd neighbor.
            across = index ^ 1
            next_x = vertices[across][1]
            commands.append(f"h{next_x - x}")
            x = next_x
            index = vertical[across]
            if index is None:
                return None
            vertical[across] = vertical[index] = None
            if index == first:
                commands.append("Z")
                break
            next_y = vertices[index][0]
            commands.append(f"v{next_y - y}")
            y = next_y
    return "".join(commands)


def _clear_hidden_rgb(image):
    # Clear only fully transparent pixels. Premultiplication here would
    # merge distinct visible colors before their contours are measured.
    image.paste((0, 0, 0, 0), mask=image.getchannel("A").point([255] + [0] * 255))


def _band(image, start, end, *, transparent, columns=False):
    # Transpose only a narrow strip, never a second full-size sheet.
    if columns:
        band = image.crop((start, 0, end, image.height)).transpose(Image.Transpose.TRANSPOSE)
    else:
        band = image.crop((0, start, image.width, end))
    if transparent:
        _clear_hidden_rgb(band)
    return band


def _palette(image):
    colors = image.getcolors(_MAX_COLORS)
    if colors and sum(color[3] == 0 for _, color in colors) < 2:
        return colors

    # A single transparent background can hide thousands of distinct RGB values.
    counts = {}
    for top in range(0, image.height, 64):
        band = _band(image, top, min(top + 64, image.height), transparent=True)
        colors = band.getcolors(_MAX_COLORS)
        if not colors:
            return None
        for count, color in colors:
            counts[color] = counts.get(color, 0) + count
        if len(counts) > _MAX_COLORS:
            return None
    return [(count, color) for color, count in counts.items()]


def _estimate_runs(image, *, transparent, columns):
    # Count changes in short windows so periodic wires do not always land
    # between samples. Measure run density on one changed line per window.
    length = image.width if columns else image.height
    samples = min(length, 16)
    window = min(length // samples, 8)
    runs = 0
    for sample in range(samples):
        start = (sample * length + length // 2) // samples - window // 2
        strip = _band(image, max(0, start - 1), start + window, transparent=transparent, columns=columns)
        pixels = strip.tobytes()
        stride = strip.width * 4
        changed = []
        for row in range(strip.height - window, strip.height):
            offset = row * stride
            if not row or pixels[offset - stride:offset] != pixels[offset:offset + stride]:
                changed.append(row)
        if not changed:
            continue
        colors = strip.load()
        row = changed[len(changed) // 2]
        previous = None
        for x in range(strip.width):
            pixel = colors[x, row]
            if pixel != previous:
                runs += len(changed)
            previous = pixel
    return runs * length // (samples * window)


def _scanlines(image, *, transparent, columns):
    length = image.width if columns else image.height
    for start in range(0, length, 64):
        band = _band(image, start, min(start + 64, length), transparent=transparent, columns=columns)
        stride = band.width * 4
        pixels = band.tobytes()
        for offset in range(0, len(pixels), stride):
            yield pixels[offset:offset + stride]
    yield b""  # Close components touching the bottom of the sheet.


def _trace(image, background, *, max_runs, max_spans, paint_order=None):
    # A diagonal crossing a bundle of vertical wires can make every row
    # distinct. Pick the cheaper axis up front, never retry with a fresh budget.
    transparent = background is None
    columns = False
    if image.width * image.height > max_runs:
        row_runs = _estimate_runs(image, transparent=transparent, columns=False)
        # Sampling can miss the ends of a diagonal. Compare axes before
        # reaching the cap, but avoid sorting column vertices on sparse sheets.
        if row_runs > max_runs * 3 // 4:
            columns = _estimate_runs(image, transparent=transparent, columns=True) < row_runs
    paths = defaultdict(list)
    remaining_runs = max_runs
    # Include the top and bottom edges of the opaque base in the SVG budget.
    remaining_spans = max_spans - (2 if background is not None else 0)
    previous = {}
    empty = frozenset()
    last_line = None
    for y, line in enumerate(_scanlines(image, transparent=transparent, columns=columns)):
        if line == last_line:
            continue
        last_line = line
        current = defaultdict(set)
        layers = []
        for run in _PIXEL_RUN.finditer(line):
            remaining_runs -= 1
            if remaining_runs < 0:
                return None
            color = run[1]
            if color == background or not color[3]:
                layers.clear()
                continue
            ends = current[color]
            start, end = run.start() // 4, run.end() // 4
            ends.add(start)
            ends.add(end)
            if paint_order is not None:
                # Bridge a gap only if every intervening run will cover this
                # layer with opaque ink. An earlier layer blocks the bridge.
                rank = paint_order[color]
                while layers and layers[-1][0] > rank:
                    layers.pop()
                if layers and layers[-1][0] == rank:
                    ends.remove(layers.pop()[1])
                    ends.remove(start)
                layers.append((rank, end))

        for color in previous.keys() | current.keys():
            # A horizontal boundary starts or stops where only one row
            # changes color. At a diagonal contact both rows change, so the
            # edges cross without a turn. Even-odd fill preserves both pixels.
            corners = previous.get(color, empty) ^ current.get(color, empty)
            if not corners:
                continue
            if len(corners) % 2 or len(corners) > 2 * remaining_spans:
                return None
            remaining_spans -= len(corners) // 2
            if columns:
                paths[color].extend((x, y) for x in corners)
            else:
                paths[color].extend((y, x) for x in sorted(corners))
        previous = current
    if columns:
        for vertices in paths.values():
            vertices.sort()
    return paths


def _translucent_fill(color):
    rgb, alpha = color[:3], color[3]
    premultiplied = [(channel * alpha + 127) // 255 for channel in rgb]
    if any((value * 255 + alpha // 2) // alpha != channel
           for channel, value in zip(rgb, premultiplied, strict=True)):
        return None
    # Cairo rounds solid ink to 16 bits, then takes the high byte on ARGB32.
    # When hex would select a neighboring byte, specify the exact ratio of
    # premultiplied ink to opacity. The complete trace is still pixel-checked.
    cairo_bytes = [((channel * alpha * 257 + 127) // 255) >> 8 for channel in rgb]
    if cairo_bytes == premultiplied:
        return "#" + bytes(rgb).hex()
    return "rgb(" + ",".join(f"{value * 100 / alpha:.8f}%" for value in premultiplied) + ")"


def _white_paper(color):
    return color[3] == 255 and min(color[:3]) >= 240


def _ruled_bands(image, *, transparent=False, limit=3, cutoff=96, divisor=5):
    """Count separated long strokes shared by both axes, capped at the required density."""
    def separated_lines(plane, target):
        width = plane.width
        stroke = bytes(max(32, width // divisor))
        pixels = plane.tobytes()
        # A frame around a photo contributes two bands on each axis.
        # Require a third separated band, regardless of stroke thickness.
        bands = 0
        on_line = False
        for start in range(0, len(pixels), width):
            present = pixels.find(stroke, start, start + width) >= 0
            if present and not on_line:
                bands += 1
                if bands == target:
                    return bands
            on_line = present
        return bands if bands >= 3 else 0

    if transparent:
        # Test visible ink against white paper without flattening the trace.
        ink = Image.new("L", image.size, 255)
        ink.paste(image, mask=image)
    else:
        ink = image.convert("L")
    ink = ink.point([0] * cutoff + [255] * (256 - cutoff))
    horizontal = separated_lines(ink, limit)
    if not horizontal:
        return 0
    return separated_lines(ink.transpose(Image.Transpose.TRANSPOSE), horizontal)


# Shaded parts illustrations use a six-bit gray ramp with a few colored
# highlights. Quantization is a property of the input, never an output step.
_GRAY_RAMP = frozenset(level * 255 // 63 for level in range(64))


def _shaded_illustration(image, colors, embedded_png):
    area = image.width * image.height
    if area > _MAX_RUNS or len(colors) > 256:
        return False
    grays = {}
    for count, (red, green, blue, alpha) in colors:
        if alpha != 255:
            return False
        if red == green == blue:
            if red not in _GRAY_RAMP:
                return False
            grays[red] = count
    # Allow a few unused levels. Require both ends of the ramp and actual
    # flat fills as well, to exclude smooth gradients and noisy shading.
    if len(grays) < 56 or 0 not in grays or 255 not in grays:
        return False
    levels = sorted(grays.values(), reverse=True)
    if sum(levels) * 10 < area * 9 or sum(levels[:8]) * 4 < area:
        return False

    # Decode a second PNG only for candidates that passed the palette gate.
    # The SVG must display its embedded drawing at exactly the captured pixels.
    with Image.open(BytesIO(embedded_png), formats=["PNG", "JPEG"]) as source:
        if (source.format != "PNG" or source.mode not in {"P", "L"} or source.size != image.size
                or source.is_animated or source.convert("RGBA").tobytes() != image.tobytes()):
            return False

    # A framed dithered photograph can share that histogram. Require at
    # least a quarter of the pixels in uninterrupted runs of eight or more.
    solid_pixels = 0
    for line in _scanlines(image, transparent=False, columns=False):
        for run in _PIXEL_RUN.finditer(line):
            length = (run.end() - run.start()) // 4
            if length >= 8:
                solid_pixels += length
        if solid_pixels * 4 >= area:
            return True
    return False


def _scaled_illustration(image, embedded):
    # Resampling creates intermediate shades and translucent margins. Check
    # the gray ramp on the indexed source and the linework on the final page.
    with Image.open(BytesIO(embedded), formats=["PNG", "JPEG"]) as source:
        if (source.format != "PNG" or source.mode not in {"P", "L"} or source.is_animated
                or source.width <= image.width or source.height <= image.height
                or source.width * source.height > _MAX_HARNESS_PIXELS):
            return False
        colors = source.convert("RGBA").getcolors(256)
        grays = [count for count, (r, g, b, a) in colors if a == 255 and r == g == b and r in _GRAY_RAMP]
        if len(grays) < 48 or sum(grays) * 4 < source.width * source.height * 3:
            return False
    return _ruled_bands(image, transparent=True, cutoff=192) >= 3


def _svg(size, paths, ordered, translucent, background=None):
    width, height = size
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    if background is not None:
        parts.append(f'<path fill="#{background[:3].hex()}" fill-rule="evenodd" d="m0 0h{width}v{height}h-{width}Z"/>')
    for color in ordered:
        path = _path(paths[color])
        if not path:
            return None
        opacity = f' fill-opacity="{color[3] / 255:.8f}"' if color[3] < 255 else ""
        fill = translucent.get(color) or "#" + color[:3].hex()
        parts.append(f'<path fill="{fill}"{opacity} fill-rule="evenodd" d="{path}"/>')
    parts.append("</svg>")
    svg = "".join(parts).encode("ascii")
    return svg if len(svg) <= _MAX_BYTES else None


def _jpeg_linework(image, *, direct):
    from PIL import ImageChops

    area = image.width * image.height
    if area > _MAX_RUNS:
        return False
    red, green, blue, alpha = image.split()
    opacity = alpha.histogram()
    if opacity[0] + opacity[255] != area:
        return False
    # Compression adds many near-white shades around ink. Require a solid
    # white base, ample visible paper and distinct lines in both directions.
    paper = ImageChops.darker(ImageChops.darker(red, green), ImageChops.darker(blue, alpha)).histogram()
    if paper[255] * 4 < area or sum(paper[240:]) * 3 < area * 2:
        return False
    if direct:
        # Without a verified SVG placement, even a double photo frame can
        # supply four bands. Require a fifth long, dark stroke on both axes.
        return opacity[255] == area and _ruled_bands(image, limit=5) >= 5
    return _ruled_bands(image, transparent=True, cutoff=144, divisor=6) >= 3


def _trace_jpeg_sheet(image, embedded, verify_placement):
    """Rebuild high-color linework without quantizing the captured pixels."""
    if embedded is not None:
        with Image.open(BytesIO(embedded), formats=["PNG", "JPEG"]) as source:
            if source.format != "JPEG" or source.size != image.size:
                return None
    if not _jpeg_linework(image, direct=embedded is None):
        return None
    if embedded is not None and not verify_placement():
        return None

    # Each plane has at most 16 ** 3 colors. Source-over at 15/255
    # yields (17 * high) * 16/17 + (17 * low) / 17, exactly 16 * high + low.
    # Leave clear pixels out of both planes and share the contour limits.
    high = image.point([17 * (v >> 4) for v in range(256)] * 3 + list(range(256)))
    low = image.point([17 * (v & 15) for v in range(256)] * 3 + [0] * 255 + [15])
    base = _trace(high, None, max_runs=_MAX_RUNS // 2, max_spans=_MAX_SHADED_SPANS // 4)
    if not base:
        return None
    detail = _trace(low, None, max_runs=_MAX_RUNS // 2, max_spans=_MAX_SHADED_SPANS * 3 // 4)
    if not detail or len(base) + len(detail) > _MAX_COLORS:
        return None
    return _svg(image.size, base | detail, sorted(base) + sorted(detail), {})


def trace_diagram(
    image: Image.Image, *, source_format: str | None = None, embedded_png: bytes | None = None,
    verify_placement=None, direct_jpeg=False,
) -> bytes | None:
    """Emit a deterministic, unscaled SVG or leave the original raster in use."""
    width, height = image.size
    if (min(width, height) <= 0 or max(width, height) > _MAX_SIDE or width * height > _MAX_PIXELS
            or image.mode not in {"1", "L", "LA", "P", "RGB", "RGBA"}
            or getattr(image, "is_animated", False)):
        return None
    # Most photographic inputs fail the palette test in their original
    # color space, before allocating another full image.
    if image.mode == "RGB" and image.getcolors(_MAX_COLORS) is None:
        return None
    rgba = image if image.mode == "RGBA" else image.convert("RGBA")
    colors = _palette(rgba)
    format_name = source_format or image.format
    if colors is None and (direct_jpeg or (format_name == "PNG" and embedded_png and verify_placement)):
        return _trace_jpeg_sheet(rgba, embedded_png, verify_placement)
    if not colors or len(colors) < 2:
        return None
    # Reject lossy translucent colors before spending the contour budget.
    translucent = {}
    for _, color in colors:
        if 0 < color[3] < 255:
            fill = _translucent_fill(color)
            if fill is None:
                return None
            translucent[bytes(color)] = fill
    count, dominant = max(colors)
    area = width * height
    layered = False
    if count * 4 < area:
        if format_name != "PNG" or not embedded_png or count * 16 < area or area > _MAX_RUNS:
            return None
        layered = _shaded_illustration(rgba, colors, embedded_png)
        if not layered:
            if not verify_placement or not _scaled_illustration(rgba, embedded_png) or not verify_placement():
                return None

    # An opaque base saves tracing every foreground boundary twice. For
    # transparent artwork unpainted cells must stay transparent instead.
    background = None
    if all(color[3] == 255 for _, color in colors):
        if max(abs(color[i] - dominant[i]) for _, color in colors for i in range(3)) < 96:
            return None
        background = bytes(dominant)

    # Diagonal wire bundles create two horizontal edges per row per
    # conductor. Reserve the larger contour budget for PNG and GIF inputs.
    png_or_gif = format_name in ("PNG", "GIF")
    max_runs = _MAX_RUNS
    max_spans = _MAX_PNG_GIF_SPANS if png_or_gif else _MAX_SPANS
    # Dense parts drawings have many small shaded areas. The verified
    # embedded-image path also caps total pixels at the scanline run budget.
    if layered:
        max_spans = _MAX_SHADED_SPANS
    # Multi-color ruled sheets have many tiny contours around printed labels.
    # Keep the normal limits for gradients, photos and unstructured JPEGs.
    clear_sheet = png_or_gif and dominant[3] == 0
    white_sheet = _white_paper(dominant) and (png_or_gif or (format_name == "JPEG" and background is not None))
    # A transparent margin and one opaque paper color share the sheet.
    # Never pool gradients or translucent ink, or flatten the traced pixels.
    sheet_pixels = count
    if clear_sheet:
        sheet_pixels += max((n for n, color in colors if _white_paper(color)), default=0)
    elif white_sheet and background is None:
        sheet_pixels += sum(n for n, color in colors if color[3] == 0)
    ruled_sheet = (clear_sheet or white_sheet) and sheet_pixels * 5 >= area * 3
    # Compression can split the white background across many near-white inks.
    if direct_jpeg and not ruled_sheet and area > max_spans and _jpeg_linework(rgba, direct=True):
        max_spans = _MAX_RULED_SPANS
    # Colored panels on dense indexed sheets can leave only 32% white paper.
    # Require eight separate rails in each direction for this larger allowance.
    indexed_sheet = (format_name == "GIF" and white_sheet and background is not None
                     and len(colors) <= 256 and count * 25 >= area * 8)
    if (indexed_sheet or ruled_sheet) and area > max_spans:
        bands = _ruled_bands(rgba, transparent=background is None, limit=8 if indexed_sheet else 3)
        harness = indexed_sheet and area <= _MAX_HARNESS_PIXELS and count * 5 >= area * 2
        if harness and bands < 3:
            bands = _ruled_bands(rgba, cutoff=144)
        # High-resolution sheets can have thin gray rules. Require a single
        # paper color over three quarters of the sheet and a grid on both axes
        # before using layered contours. Eight bands still gate the dense limits.
        if indexed_sheet and bands < 3 and area <= _MAX_PALE_GRID_PIXELS and count * 4 >= area * 3:
            pale_bands = _ruled_bands(rgba, limit=8, cutoff=192)
            if pale_bands >= 6:
                harness = True
                bands = pale_bands
        if harness and bands >= 3:
            layered = True
        if indexed_sheet and bands >= 8:
            max_spans = _MAX_DENSE_GIF_SPANS
            if harness:
                max_runs = _MAX_DENSE_GIF_RUNS
        elif indexed_sheet and bands >= 3 and count * 3 >= area:
            max_spans = _MAX_INDEXED_GIF_SPANS
        elif ruled_sheet and bands >= 3:
            max_spans = _MAX_RULED_SPANS
    # Paint larger fills first. Only opaque, verified panels and shading
    # can cover an earlier layer completely.
    paint_order = None
    if layered:
        paint_order = {bytes(color): rank for rank, (_, color) in enumerate(sorted(colors, reverse=True))}
    paths = _trace(rgba, background, max_runs=max_runs, max_spans=max_spans, paint_order=paint_order)
    if not paths:
        return None
    ordered = sorted(paths, key=paint_order.get) if paint_order is not None else sorted(paths)
    return _svg(rgba.size, paths, ordered, translucent, background)
