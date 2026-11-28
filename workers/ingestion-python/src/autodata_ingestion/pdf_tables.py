"""Recover native PDF tables when clipped cells and text agree."""

from itertools import groupby
from math import isfinite
from typing import NamedTuple


PDF_TABLE_LAYOUT = "native-pdf-table-v1"

_PATH_SEGMENTS = frozenset({b"m", b"l", b"c", b"v", b"y", b"h"})
_PATH_END = frozenset({b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"n"})
_MAX_CELLS = 512


class _Box(NamedTuple):
    left: float
    top: float
    right: float
    bottom: float

    def contains(self, other):
        return (self.left <= other.left <= other.right <= self.right
                and self.top <= other.top <= other.bottom <= self.bottom)

    def overlaps(self, other):
        return (self.left < other.right and other.left < self.right
                and self.top < other.bottom and other.top < self.bottom)


def _clipped_cells(page):
    media = tuple(map(float, page.mediabox))
    if (page.rotation != 0 or page.user_unit != 1 or media[:2] != (0, 0)
            or tuple(map(float, page.cropbox)) != media):
        return []
    page_box = _Box(0, 0, media[2], media[3])
    cells = set()
    rectangle = None
    path_started = False

    def measure(operator, operands, matrix, _text_matrix):
        nonlocal rectangle, path_started
        if operator == b"re":
            rectangle = None
            a, b, c, d, tx, ty = map(float, matrix)
            if not path_started and b == c == 0 and a and d:
                x, y, w, h = map(float, operands)
                left, right = sorted((a * x + tx, a * (x + w) + tx))
                top, bottom = sorted((page_box.bottom - (d * y + ty), page_box.bottom - (d * (y + h) + ty)))
                box = _Box(*(round(value, 2) for value in (left, top, right, bottom)))
                if (all(map(isfinite, box)) and page_box.contains(box)
                        and box.right - box.left >= 10 and box.bottom - box.top >= 6):
                    rectangle = box
            path_started = True
        elif operator in _PATH_SEGMENTS:
            rectangle, path_started = None, True
        elif operator in (b"W", b"W*") and rectangle is not None:
            cells.add(rectangle)
            if len(cells) > _MAX_CELLS:
                raise ValueError("PDF cell count exceeds the native table limit")
        elif operator in _PATH_END:
            rectangle, path_started = None, False

    page.extract_text(visitor_operand_before=measure)
    return sorted(cells, key=lambda cell: (cell.top, cell.bottom, cell.left))


def _adjacent_runs(items, touches):
    run = []
    for item in items:
        if run and not touches(run[-1], item):
            yield run
            run = []
        run.append(item)
    if run:
        yield run


def _row_groups(cells):
    # A producer may draw a thin rule between two neighboring clips.
    by_columns = {}
    for _, same_height in groupby(cells, key=lambda cell: (cell.top, cell.bottom)):
        for row in _adjacent_runs(same_height, lambda left, right: 0 <= right.left - left.right <= 1):
            if len(row) >= 2:
                columns = tuple((cell.left, cell.right) for cell in row)
                by_columns.setdefault(columns, []).append(row)
    for matching_columns in by_columns.values():
        yield from _adjacent_runs(matching_columns, lambda above, below: 0 <= below[0].top - above[0].bottom <= 1)


def _read_rows(rows, words):
    result = []
    for row in rows:
        row_box = _Box(row[0].left, row[0].top, row[-1].right, row[0].bottom)
        cells = [[] for _ in row]
        for box, text in words:
            if row_box.overlaps(box):
                matches = [i for i, cell in enumerate(row) if cell.contains(box)]
                if len(matches) != 1:
                    return []
                cells[matches[0]].append((box, text))
        if any(not cell for cell in cells):
            return []
        result.append([" ".join(text for _, text in sorted(cell)) for cell in cells])
    return result


def native_pdf_tables(page, layout, segments):
    """Return table blocks indexed by the untouched source segment offsets."""
    if layout is None or len(segments) < 3:
        return {}
    try:
        cells = _clipped_cells(page)
        if not cells or (float(layout.attrib["width"]), float(layout.attrib["height"])) != (
            float(page.mediabox.width), float(page.mediabox.height),
        ):
            return {}
        words = [
            (_Box(*(float(word.attrib[axis]) for axis in ("xMin", "yMin", "xMax", "yMax"))), word.text)
            for word in layout.findall(".//{*}word") if word.text
        ]
        source = [block.get("text") if block.get("kind") in {"text", "heading"} else None for block in segments]
        tables = {}
        for rows in _row_groups(cells):
            if len(rows) < 3:
                continue
            values = _read_rows(rows, words)
            if not values:
                continue
            header, *body = values
            if (not all(any(map(str.isalpha, cell)) and not any(map(str.isdigit, cell)) for cell in header)
                    or not all(any(character.isdigit() for cell in row for character in cell) for row in body)):
                continue
            lines = [" ".join(row) for row in values]
            matches = [start for start in range(len(source) - len(lines) + 1)
                       if source[start:start + len(lines)] == lines]
            if len(matches) == 1:
                start, = matches
                end = start + len(lines)
                if any(start < stop and begin < end for begin, (stop, _) in tables.items()):
                    return {}
                tables[start] = (end, {"kind": "table", "columns": header, "rows": body})
        return tables
    except Exception:
        # Unproven cell geometry leaves the native text projection usable.
        return {}
