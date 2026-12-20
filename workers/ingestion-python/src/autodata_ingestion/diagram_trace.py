"""Trace exact pixel boundaries of flat-color Workshop diagrams."""

from __future__ import annotations

import re

from PIL import Image


_MAX_SIDE = 8_192
_MAX_PIXELS = 16_000_000
_MAX_COLORS = 256
_MAX_RUNS = 500_000
_MAX_SPANS = 99_000
_MAX_BYTES = 4 * 1024 * 1024
_PIXEL_RUN = re.compile(rb"(.{4})\1*", re.DOTALL)


def _difference(runs, covered):
    """Yield disjoint intervals of one scanline exposed on the next."""
    index = 0
    for left, right in runs:
        while index < len(covered) and covered[index][1] <= left:
            index += 1
        while index < len(covered) and covered[index][0] < right:
            start, end = covered[index]
            if start > left:
                yield left, start
            left = max(left, end)
            if left >= right:
                break
            index += 1
        if left < right:
            yield left, right


class _Contours:
    """Directed horizontal edges joined by verticals at the same grid x."""

    def __init__(self):
        self.edges = []
        self.next_edge = []
        self.open_ends = {}

    def add(self, start, y, end):
        # A horizontal edge's two ends each meet one vertical segment.
        # Pair them in scan order to emit even long verticals as one command.
        index = len(self.edges)
        self.edges.append((start, y, end))
        previous = self.open_ends.pop(start, None)
        if previous is None:
            self.open_ends[start] = index
        else:
            self.next_edge[previous] = index
        following = self.open_ends.pop(end, None)
        self.next_edge.append(following)
        if following is None:
            self.open_ends[end] = index

    def path(self):
        if self.open_ends:
            return None
        commands = []
        for first, (left, top, _) in enumerate(self.edges):
            if self.next_edge[first] is None:
                continue
            commands.append(f"M{left} {top}")
            index = first
            while True:
                commands.append(f"H{self.edges[index][2]}")
                following = self.next_edge[index]
                self.next_edge[index] = None
                if following == first:
                    commands.append("Z")
                    break
                if following is None:
                    return None
                index = following
                commands.append(f"V{self.edges[index][1]}")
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
    paths = {}
    remaining_runs = _MAX_RUNS
    previous = {}
    last_line = None
    for y, line in enumerate(_scanlines(image, transparent=background is None)):
        if line == last_line:
            continue
        last_line = line
        current = {}
        for run in _PIXEL_RUN.finditer(line):
            remaining_runs -= 1
            if remaining_runs < 0:
                return None
            color = run[1]
            if color != background and color[3]:
                current.setdefault(color, []).append((run.start() // 4, run.end() // 4))

        for color in previous.keys() | current.keys():
            before = previous.get(color, ())
            after = current.get(color, ())
            if before == after:
                continue
            if color not in paths:
                paths[color] = _Contours()
            contour = paths[color]
            # Close the old region first at diagonal pixel contacts. This
            # keeps single-pixel gaps, isolated terminals and holes distinct.
            for left, right in _difference(before, after):
                contour.add(right, y, left)
            for left, right in _difference(after, before):
                contour.add(left, y, right)
        if sum(len(contour.edges) for contour in paths.values()) > _MAX_SPANS:
            return None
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
