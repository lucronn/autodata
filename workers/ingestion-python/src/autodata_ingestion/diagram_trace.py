"""Trace exact pixel boundaries of flat-color Workshop diagrams."""

from __future__ import annotations

from collections import defaultdict
import re

from PIL import Image


_MAX_SIDE = 8_192
_MAX_PIXELS = 16_000_000
_MAX_COLORS = 256
_MAX_RUNS = 500_000
_MAX_SPANS = 99_000
_MAX_BYTES = 4 * 1024 * 1024
_PIXEL_RUN = re.compile(rb"(.{4})\1*", re.DOTALL)


class _Contours:
    """Closed orthogonal paths for one color under the even-odd fill rule."""

    def __init__(self):
        self.vertices = []
        self.vertical = []
        self.open_ends = {}

    def add_row(self, y, corners):
        # Sorted pairs are horizontal edges. Pair consecutive corners in the
        # same column as well, so every vertex has exactly two neighbors.
        for x in sorted(corners):
            index = len(self.vertices)
            self.vertices.append((x, y))
            above = self.open_ends.pop(x, None)
            self.vertical.append(above)
            if above is None:
                self.open_ends[x] = index
            else:
                self.vertical[above] = index

    def path(self):
        if self.open_ends:
            return None
        commands = []
        for first in range(0, len(self.vertices), 2):
            if self.vertical[first] is None:
                continue
            left, top = self.vertices[first]
            commands.append(f"M{left} {top}")
            index = first
            while True:
                # The other end of a horizontal edge is its even/odd neighbor.
                across = index ^ 1
                commands.append(f"H{self.vertices[across][0]}")
                index = self.vertical[across]
                if index is None:
                    return None
                self.vertical[across] = self.vertical[index] = None
                if index == first:
                    commands.append("Z")
                    break
                commands.append(f"V{self.vertices[index][1]}")
        return "".join(commands)


def _bands(image, *, transparent):
    # Normalize invisible RGB without a second full-size allocation. Premultiplying
    # keeps opaque colors and alpha intact, so partial opacity can still be rejected.
    width, height = image.size
    for top in range(0, height, 64):
        band = image.crop((0, top, width, min(top + 64, height)))
        yield band.convert("RGBa") if transparent else band


def _palette(image):
    colors = image.getcolors(_MAX_COLORS)
    if colors and sum(color[3] == 0 for _, color in colors) < 2:
        return colors

    # A single transparent background can hide thousands of distinct RGB values.
    counts = {}
    for band in _bands(image, transparent=True):
        colors = band.getcolors(_MAX_COLORS)
        if not colors:
            return None
        for count, color in colors:
            counts[color] = counts.get(color, 0) + count
        if len(counts) > _MAX_COLORS:
            return None
    return [(count, color) for color, count in counts.items()]


def _scanlines(image, *, transparent):
    stride = image.width * 4
    for band in _bands(image, transparent=transparent):
        pixels = band.tobytes()
        for offset in range(0, len(pixels), stride):
            yield pixels[offset:offset + stride]
    yield b""  # Close components touching the bottom of the sheet.


def _trace(image, background):
    paths = defaultdict(_Contours)
    remaining_runs = _MAX_RUNS
    # Include the top and bottom edges of the opaque base in the SVG budget.
    remaining_spans = _MAX_SPANS - (2 if background is not None else 0)
    previous = {}
    empty = frozenset()
    last_line = None
    for y, line in enumerate(_scanlines(image, transparent=background is None)):
        if line == last_line:
            continue
        last_line = line
        current = defaultdict(set)
        for run in _PIXEL_RUN.finditer(line):
            remaining_runs -= 1
            if remaining_runs < 0:
                return None
            color = run[1]
            if color != background and color[3]:
                ends = current[color]
                ends.add(run.start() // 4)
                ends.add(run.end() // 4)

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
            paths[color].add_row(y, corners)
        previous = current
    return paths


def trace_diagram(image: Image.Image) -> bytes | None:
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
    if not colors or len(colors) < 2 or any(color[3] not in (0, 255) for _, color in colors):
        return None
    count, dominant = max(colors)
    if count * 4 < width * height:
        return None

    # An opaque base saves tracing every foreground boundary twice. For
    # transparent artwork unpainted cells must stay transparent instead.
    background = None
    if all(color[3] for _, color in colors):
        if max(abs(color[i] - dominant[i]) for _, color in colors for i in range(3)) < 96:
            return None
        background = bytes(dominant)

    paths = _trace(rgba, background)
    if not paths:
        return None
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    if background is not None:
        parts.append(f'<path fill="#{background[:3].hex()}" fill-rule="evenodd" d="M0 0H{width}V{height}H0Z"/>')
    for color, contour in sorted(paths.items()):
        path = contour.path()
        if not path:
            return None
        parts.append(f'<path fill="#{color[:3].hex()}" fill-rule="evenodd" d="{path}"/>')
    parts.append("</svg>")
    svg = "".join(parts).encode("ascii")
    return svg if len(svg) <= _MAX_BYTES else None
