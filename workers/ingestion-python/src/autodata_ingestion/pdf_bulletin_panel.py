"""Recover a measured first-page bulletin header painted after the article text."""

import re
from datetime import datetime
from typing import NamedTuple

from .article_document import segment_plain_article_text
from .pdf_figure_order import _layout_line_text, _rectangle, _visual_rows


_NUMBER = "BULLETIN NUMBER:"
_AUDIENCE = "INFORMATION FOR:"
_CHECK = "\uf0fc"
_BULLET = "\uf0b7"


def bulletin_panel_candidate(text):
    return _NUMBER in text and _CHECK in text and _AUDIENCE in text.replace("\xad", "")


def bulletin_header_fields(lines):
    """Keep each label with its value and the audience with its notice."""
    return [" ".join(lines[start:end]) for start, end in ((0, 2), (2, 4), (4, 6), (6, len(lines)))]


class BulletinPanel(NamedTuple):
    text: str
    order: list[int]
    header_size: int

    def preview(self, page_texts):
        lines = self.text.splitlines()
        header = bulletin_header_fields(lines[:self.header_size])
        first, _, rest = page_texts[1][1].partition("\n")
        page = "\n".join(header + lines[self.header_size:]) + " " + first
        return ((1, page), (2, rest), *page_texts[2:])

    def remap(self, joins):
        """Keep a measured wrap only when its two source lines are still adjacent."""
        return [index for index, previous in enumerate(self.order)
                if index > self.header_size and previous in joins and self.order[index - 1] == previous - 1]


def _key(text):
    return "".join(text.replace("\xad", "").split())


def _lines(layout):
    return [
        (_layout_line_text(line), _rectangle(line.attrib[axis] for axis in ("xMin", "yMin", "xMax", "yMax")))
        for line in layout.findall(".//{*}line")
    ]


def _panel_fields(fields):
    """Only the keyed number/date/group column and a complete recipient panel qualify."""
    if (not 12 <= len(fields) <= 22 or fields[0] != _NUMBER or fields[2] != "ISSUE DATE:"
            or fields[4] != "GROUP:" or fields[8] != "IMPORTANT SERVICE"
            or fields[9].replace("\xad", "") != _AUDIENCE
            or not re.fullmatch(r"[A-Z]{2}\d{2}-[A-Z]-\d{3}[A-Z]?", fields[1])
            or not re.fullmatch(r"[A-Z]{3,9} (?:19|20)\d{2}", fields[3])
            or not all(re.fullmatch(r"[A-Z][A-Z &/-]{2,50}", item) for item in fields[5:8])):
        return False
    try:
        datetime.strptime(fields[3], "%B %Y")
    except ValueError:
        return False
    return all(re.fullmatch(_CHECK + r" [A-Z][A-Z &/-]{1,45}", line) for line in fields[10:])


def _column(lines):
    return [_key(text) for text, _ in sorted(lines, key=lambda line: line[1][1])]


def _body_order(lines, start, measured, width):
    """Match all body ink in order, inserting the two delayed headings only between exact lines."""
    headings = [_key(line) for line in lines[start + 6:start + 8]]
    body = []
    locations = {}
    offset = 0
    for row in _visual_rows(measured):
        text = "".join(_key(value) for value, _ in row)
        if text in headings:
            if (len(row) != 1 or offset in locations or headings.index(text) != len(locations)
                    or abs(row[0][1][0] + row[0][1][2] - width) > width * .06):
                return None
            locations[offset] = start + 6 + len(locations)
        else:
            body.append(text)
            offset += len(text)
    if len(locations) != 2 or 0 in locations or "".join(body) != _key("".join(lines[:start])):
        return None
    order = []
    offset = 0
    for index, line in enumerate(lines[:start]):
        if offset in locations:
            order.append(locations.pop(offset))
        order.append(index)
        offset += len(_key(line))
    return None if locations else order


def native_pdf_bulletin_panel(layouts, page_texts, *, step_parser=None):
    """Use both native readers to prove the side columns and a cross-page sentence."""
    if not layouts or not page_texts:
        return None
    try:
        (page, text), (following, next_page) = page_texts[:2]
    except (TypeError, ValueError):
        return None
    if (page != 1 or following != 2 or not isinstance(text, str) or not isinstance(next_page, str)
            or not text.strip() or not next_page.strip()):
        return None
    lines = text.splitlines()
    first = next_page.splitlines()[0]
    if lines.count(_NUMBER) != 1:
        return None
    start = lines.index(_NUMBER)
    fields = lines[start:]
    if (not start or not _panel_fields(fields) or not re.search(r"\b(?:a|an|the)$", lines[start - 1])
            or not re.match(r"[a-z]", first)):
        return None
    try:
        _, _, width, height = _rectangle((0, 0, layouts[1].attrib["width"], layouts[1].attrib["height"]))
        if any(float(layouts[2].attrib[axis]) != size for axis, size in (("width", width), ("height", height))):
            return None
        page = _lines(layouts[1])
        following = min(_lines(layouts[2]), key=lambda line: line[1][1])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    if any(x < 0 or y < 0 or end > width or bottom > height for _, (x, y, end, bottom) in [*page, following]):
        return None
    header = [line for line in page if line[1][3] <= height * .21]
    left = [line for line in header if line[1][2] <= width * .4]
    right = [line for line in header if line[1][0] >= width * .6]
    if (len(header) != len(left) + len(right) or _column(left) != [_key(item) for item in fields[8:]]
            or _column(right) != [_key(item) for item in fields[:6]]):
        return None
    body = [line for line in page if line[1][1] > height * .21]
    if not body or len(header) + len(body) != len(page):
        return None
    last, (x, top, end, bottom) = max(body, key=lambda line: line[1][3])
    head, (next_x, next_top, _, next_bottom) = following
    if (_key(last) != _key(lines[start - 1]) or _key(head) != _key(first)
            or end - x < width * .65 or bottom < height * .88 or next_top > height * .12
            or abs(x - next_x) > 1 or abs((bottom - top) - (next_bottom - next_top)) > 1):
        return None
    order = _body_order(lines, start, body, width)
    if not order:
        return None
    header_order = [*range(start, start + 6), *range(start + 8, len(lines))]
    order = header_order + order
    lines[start + 9] = _AUDIENCE
    for index in range(start + 10, len(lines)):
        lines[index] = "✓" + lines[index][1:]
    for index in range(start):
        if lines[index].startswith(_BULLET + " "):
            lines[index] = "•" + lines[index][1:]
    text = "\n".join(lines[index] for index in order)
    segments = segment_plain_article_text(text, step_parser=step_parser)
    next_segments = segment_plain_article_text(next_page, step_parser=step_parser)
    if (len(segments) != len(order) or segments[-1] != {"kind": "text", "text": lines[start - 1]}
            or not next_segments or next_segments[0] != {"kind": "text", "text": first}):
        return None
    return BulletinPanel(text, order, len(header_order))
