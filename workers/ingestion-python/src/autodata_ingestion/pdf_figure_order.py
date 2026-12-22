"""Find visible gaps for directly drawn figures on a simple native PDF page."""

import math
import re
import subprocess
from datetime import datetime
from typing import NamedTuple
from xml.etree import ElementTree


_AMBIGUOUS_OPERATORS = frozenset({
    b"W", b"W*", b"gs", b"Tr", b"Ts", b"BDC", b"INLINE IMAGE",
})

_WORDLESS_TEXT_SETUP = frozenset({b"Tf", b"TL"})
PDF_DOCUMENT_DATE_LAYOUT = "native-pdf-document-date-v1"
PDF_DOCUMENT_HEADER_LAYOUT = "native-pdf-document-header-v1"
_PATH_BUILDERS = frozenset({b"m", b"l", b"c", b"v", b"y", b"h", b"re"})
_PATH_PAINTS = frozenset({b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"})


def normalized_native_pdf_text(value):
    return "\n".join(line for raw in value.splitlines() if (line := re.sub(r"[ \t]+", " ", raw).strip()))


def _upright_matrix(matrix):
    return (
        len(matrix) == 6 and all(math.isfinite(value) for value in matrix)
        and matrix[0] > 0 and matrix[3] > 0 and matrix[1] == matrix[2] == 0
    )


def _visit_figure_operators(page, visit, **options):
    # pypdf exposes BI/ID/EI images in paint order in page.inline_images.
    # Use that order only to bind the decoded pixels to each transform. The
    # measured positions, not the paint order, determine the reading order.
    inline = getattr(page, "inline_images", None)
    if not inline:
        return page.extract_text(visitor_operand_before=visit, **options)
    keys = iter(inline)

    def dispatch(operator, operands, matrix, text_matrix):
        if operator == b"INLINE IMAGE":
            key = next(keys, None)
            settings = operands["settings"]
            if (key is None or not _upright_matrix(matrix) or min(matrix[0], matrix[3]) < 64
                    or any(k in settings for k in ("/IM", "/ImageMask", "/Mask", "/SMask", "/OC", "/D", "/Decode"))):
                raise ValueError("ambiguous inline PDF image")
            operator, operands = b"Do", [key]
        visit(operator, operands, matrix, text_matrix)

    text = page.extract_text(visitor_operand_before=dispatch, **options)
    if next(keys, None) is not None:
        raise ValueError("unmatched inline PDF image")
    return text


def is_single_wordless_figure(page, image_key):
    """Prove one direct image is the only painted content on the page."""
    if not isinstance(image_key, str):
        return False
    bounds = None
    text_open = False
    saved_states = 0

    def visit_operand(operator, operands, matrix, _text_matrix):
        nonlocal bounds, text_open, saved_states
        if (operator == b"BT" and not text_open) or (operator == b"ET" and text_open):
            text_open = not text_open
            return
        if text_open and operator in _WORDLESS_TEXT_SETUP:
            return
        if not text_open and operator in (b"q", b"Q", b"cm"):
            saved_states += int(operator == b"q") - int(operator == b"Q")
            if saved_states < 0:
                raise ValueError("invalid wordless PDF graphics state")
            return
        if (text_open or operator != b"Do" or bounds is not None or list(operands) != [image_key]
                or not _upright_matrix(matrix)):
            raise ValueError("ambiguous wordless PDF figure")
        width, _, _, height, left, bottom = matrix
        bounds = (left, bottom, width, height)

    try:
        if page.rotation != 0 or page.get("/Annots") or page.get("/Group"):
            return False
        if image_key not in (getattr(page, "inline_images", None) or ()):
            image = page["/Resources"]["/XObject"][image_key]
            if image.get("/Subtype") != "/Image" or any(k in image for k in ("/Mask", "/SMask", "/ImageMask", "/OC")):
                return False
        if _visit_figure_operators(page, visit_operand).strip() or bounds is None or text_open or saved_states:
            return False
        crop = tuple(map(float, page.cropbox))
        media = tuple(map(float, page.mediabox))
    except Exception:
        return False

    left, bottom, width, height = bounds
    return width >= 64 and height >= 64 and all(
        all(map(math.isfinite, (x0, y0, x1, y1)))
        and x0 <= left and left + width <= x1 and y0 <= bottom and bottom + height <= y1
        for x0, y0, x1, y1 in (crop, media)
    )


def _rectangle(values):
    left, bottom, right, top = map(float, values)
    if not all(math.isfinite(value) for value in (left, bottom, right, top)) or not (left < right and bottom < top):
        raise ValueError("invalid PDF rectangle")
    return left, bottom, right, top


def _contains_figure(rectangle, figure, *, rounding=0):
    left, bottom, right, top = rectangle
    x0, y0, x1, y1 = figure
    return left <= x0 + rounding and bottom <= y0 + rounding and right >= x1 - rounding and top >= y1 - rounding


def _links_clear_of_figure(page, figure):
    x0, y0, x1, y1 = figure
    for reference in page.get("/Annots", ()):
        link = reference.get_object()
        if link.get("/Subtype") != "/Link" or link.get("/AP"):
            return False
        left, bottom, right, top = _rectangle(link["/Rect"])
        if right > x0 and left < x1 and top > y0 and bottom < y1:
            return False
    return True


def native_pdf_layout(payload, page_count):
    """Return measured pages in document order for a bounded native PDF."""
    try:
        result = subprocess.run(
            ["pdftotext", "-f", "1", "-l", str(page_count), "-bbox-layout", "-", "-"],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=True,
        )
        pages = ElementTree.fromstring(result.stdout).findall(".//{*}page")
    except (OSError, subprocess.SubprocessError, ElementTree.ParseError):
        return {}
    return dict(enumerate(pages, start=1)) if len(pages) == page_count else {}


def _layout_line_text(line):
    return " ".join(word.text or "" for word in line.findall("{*}word"))


_PRINTED_BULLETIN = re.compile(
    r"(?P<clock>[0-9]{1,2}/[0-9]{1,2}/[0-9]{2}, [0-9]{1,2}:[0-9]{2} [AP]M)[ \n]"
    r"(?P<title>[0-9]{2} [0-9]{2} [0-9]{2}_[^\n]{1,220})\n(?P<url>about:blank[ \n])?"
)
_COPYRIGHT_LINE = re.compile(r"Copyright ©(?:19|20)[0-9]{2} [A-Za-z0-9 &'.,-]{1,100}, (?:Inc|LLC)\.")


class PrintedBulletin(NamedTuple):
    header: tuple[str, str]
    extra_title: str
    toolbar: str
    url: str
    notice: str
    pages: list[tuple[int, str]]

    def preview(self):
        pages = list(self.pages)
        if self.extra_title:
            pages[0] = (1, self.extra_title + "\n" + pages[0][1])
        if self.notice:
            pages[-1] = (len(pages), pages[-1][1] + "\n" + self.notice)
        return tuple(pages)

    def trim_layout(self, layout, page):
        """Remove the same lines from the placement evidence, including split fields."""
        if layout is None:
            return
        locations = {}
        for block in layout.findall(".//{*}block"):
            for line in block.findall("{*}line"):
                locations.setdefault(_layout_line_text(line), []).append((block, line))
        fields = [self.header, (self.url, f"{page}/{len(self.pages)}")]
        if self.notice:
            fields.append((self.notice,))
        if page == 1 and self.toolbar:
            fields.append((self.toolbar,))
        for group in fields:
            parts = [part for part in group if part]
            whole = " ".join(parts)
            if whole in locations:
                parts = [whole]
            if all(len(locations.get(text, ())) == 1 for text in parts):
                for text in parts:
                    (block, line), = locations[text]
                    block.remove(line)


def printed_bulletin(page_texts, page_count):
    """Only a complete native print run can establish the repeated browser margins."""
    if page_count < 2 or len(page_texts) != page_count:
        return None
    first = page_texts[0][1]
    match = _PRINTED_BULLETIN.match(first)
    if not match or not match["title"].isupper():
        return None
    try:
        datetime.strptime(match["clock"], "%m/%d/%y, %I:%M %p")
    except ValueError:
        return None
    prefix = match[0]
    pages = []
    for expected, (index, text) in enumerate(page_texts, 1):
        # Chrome can paint the footer immediately after the header, ahead
        # of the article. A fraction anywhere else can be a specification.
        margin = f"{prefix}{index}/{page_count}"
        if index != expected or not (text.startswith(margin + "\n") or text == margin):
            return None
        pages.append((index, text[len(margin) + 1:]))
    notice = first.rsplit("\n", 1)[-1]
    if _COPYRIGHT_LINE.fullmatch(notice) and all(body.rsplit("\n", 1)[-1] == notice for _, body in pages):
        pages = [(i, body.rpartition("\n")[0]) for i, body in pages]
    else:
        notice = ""
    if not any(body for _, body in pages):
        return None

    # Some prints include the viewer controls just above the actual SIB
    # headings. Only those exact headings prove both the ID and the title.
    title = match["title"]
    number, name = title.split("_", 1)
    first_lines = pages[0][1].split("\n", 3)
    controls = re.fullmatch(r"arrow_back\s*print\s*share\s*star_border", first_lines[0])
    headings = first_lines[1:3] if controls else first_lines[:2]
    toolbar = ""
    if len(headings) == 2 and headings[0].removeprefix("- ") == f"SIB {number}" and headings[1] == name:
        title = ""
        if controls:
            toolbar = first_lines[0]
            pages[0] = (1, pages[0][1].partition("\n")[2])
    return PrintedBulletin((match["clock"], match["title"]), title, toolbar,
                           (match["url"] or "").strip(), notice, pages)


_DATE_LINE = re.compile(r"(?:[A-Za-z]{3,9} \d{1,2},? \d{4}|\d{1,2} [A-Za-z]{3,9} \d{4})")
_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y")


def native_pdf_document_dates(layout, segments, *, bulletin=None):
    """Identify exact standalone date values in the first page header."""
    if bulletin and not bulletin.extra_title and len(segments) >= 3:
        # The existing SIB number and name prove the adjacent issue date slot.
        issue = segments[2].get("text", "")
        source_lines = bulletin.pages[0][1].split("\n", 3)
        if (len(source_lines) >= 3 and source_lines[2] == issue and segments[2].get("kind") == "text"
                and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", issue)):
            try:
                datetime.strptime(issue, "%Y-%m-%d")
            except ValueError:
                pass
            else:
                return [2]
    if layout is None:
        return []
    try:
        header_bottom = float(layout.attrib["height"]) / 4
        measured = [_layout_line_text(line) for line in layout.findall(".//{*}line")
                    if 0 <= float(line.attrib["yMin"]) < float(line.attrib["yMax"]) <= header_bottom]
    except (KeyError, ValueError):
        return []
    dates = []
    for index, block in enumerate(segments):
        if block.get("kind") != "text":
            break
        text = block["text"]
        if not _DATE_LINE.fullmatch(text) or measured.count(text) != 1:
            continue
        for date_format in _DATE_FORMATS:
            try:
                datetime.strptime(text, date_format)
            except ValueError:
                continue
            dates.append(index)
            break
    return dates


_HEADER_NOTICE = re.compile(r"^(?:warning|caution|danger|note|important|notice)\b", re.IGNORECASE)


def native_pdf_header_fields(layout, segments, dates):
    """Verify a two-column field group above its separate document date."""
    if layout is None or len(dates) != 1 or dates[0] < 2:
        return []
    date_index = dates[0]
    try:
        date_text = segments[date_index]["text"]
        lines = [
            (_layout_line_text(line), _rectangle(line.attrib[key] for key in ("xMin", "yMin", "xMax", "yMax")))
            for line in layout.findall(".//{*}line")
        ]
        date_box, = (box for text, box in lines if text == date_text)
        rows = {}
        for field, (left, top, right, bottom) in lines:
            if bottom <= date_box[1]:
                rows.setdefault((round(top, 1), round(bottom, 1)), []).append((left, right, field))
    except (KeyError, ValueError):
        return []
    if len(rows) != date_index:
        return []

    ordered = [(band, sorted(fields)) for band, fields in sorted(rows.items())]
    ((top, bottom), first), (_, second) = ordered[:2]
    height = bottom - top
    if not (len(first) == len(second) == 2 and height > 0 and first[1][0] - first[0][1] >= 2 * height
            and date_box[1] - ordered[-1][0][1] >= height):
        return []
    columns = [left for left, _, _ in first]
    for index, ((row_top, row_bottom), fields) in enumerate(ordered):
        # Some rows omit one field. Keep the exact source order of both columns.
        starts = [next((i for i, start in enumerate(columns) if abs(left - start) <= 0.5), None)
                  for left, _, _ in fields]
        if (len(fields) > 2 or (index < 2 and starts != [0, 1]) or None in starts or len(set(starts)) != len(starts)
                or abs(row_bottom - row_top - height) > 0.3
                or (len(fields) == 2 and fields[1][0] - fields[0][1] < 2 * height)):
            return []
        if index and not 0 <= row_top - ordered[index - 1][0][1] <= height:
            return []
        if any(len(value.split()) > 8 or _HEADER_NOTICE.match(value) or value.endswith((".", "?", "!"))
               for _, _, value in fields):
            return []
        if segments[index].get("kind") != "text" or segments[index]["text"] != " ".join(value for _, _, value in fields):
            return []
    return list(range(date_index))


def leading_figure_text_gap(page, layout, text, image_key):
    """Place a single direct image above all text shown on its PDF page."""
    figure = None

    def visit_operand(operator, operands, matrix, _text_matrix):
        nonlocal figure
        if operator == b"Do":
            if figure is not None or list(operands) != [image_key] or not _upright_matrix(matrix):
                raise ValueError("ambiguous PDF image transform")
            width, _, _, height, left, bottom = matrix
            figure = _rectangle((left, bottom, left + width, bottom + height))

    try:
        media = _rectangle(page.mediabox)
        group = page.get("/Group")
        if group is not None and group.get_object().get("/S") != "/Transparency":
            return None
        if (page.rotation != 0 or page.user_unit != 1
                or media[:2] != (0, 0) or _rectangle(page.cropbox) != media):
            return None
        image = page["/Resources"]["/XObject"][image_key]
        if image.get("/Subtype") != "/Image" or any(key in image for key in ("/Mask", "/SMask", "/ImageMask", "/OC")):
            return None
        # The text callbacks can combine several positions. Use only the
        # drawing transform here and read visible text bounds independently.
        if normalized_native_pdf_text(page.extract_text(visitor_operand_before=visit_operand)) != text:
            return None
        if figure is None or not _contains_figure(media, figure) or not _links_clear_of_figure(page, figure):
            return None
        _, _, width, height = media
        figure_bottom = height - figure[1]
        if layout is None:
            return None
        if (float(layout.attrib["width"]), float(layout.attrib["height"])) != (width, height):
            return None
        lines = layout.findall(".//{*}line")
        if not lines or not all(
            figure_bottom < float(line.attrib["yMin"]) < float(line.attrib["yMax"]) <= height
            for line in lines
        ):
            return None
        # Anchor the visible layer to the reading text before putting the
        # figure first. The PDF can list its columns in either order.
        first = text.splitlines()[0]
        if any(_layout_line_text(line) == first for line in lines):
            return 0
    except Exception:
        # Layout is optional when the PDF reader or utility cannot prove it.
        return None
    return None


_STRUCTURED_LINE = re.compile(
    r"^(?:\d|[•*\-–—]|(?:note|caution|warning|danger|important|notice)\b)", re.IGNORECASE,
)


def native_pdf_paragraph_continuations(layout, segments, *, join_instructions=False):
    """Find physical line wraps whose text and order match the projection."""
    if layout is None or len(segments) < 2:
        return []

    pairs = {}
    for index, (previous, next_block) in enumerate(zip(segments, segments[1:]), start=1):
        if previous.get("kind") == next_block.get("kind") == "text":
            before, after = previous["text"], next_block["text"]
            step = join_instructions and re.match(r"^\d+[.)]\s", before)
            if (step or not _STRUCTURED_LINE.match(before)) and not _STRUCTURED_LINE.match(after):
                pairs.setdefault((before, after), []).append(index)

    continuations = set()
    measured = set()
    try:
        page_width = float(layout.attrib["width"])
        for block in layout.findall(".//{*}block"):
            lines = block.findall("{*}line")
            if len(lines) < 2:
                continue
            boxes = [
                _rectangle(line.attrib[axis] for axis in ("xMin", "yMin", "xMax", "yMax"))
                for line in lines
            ]
            width = max(right - left for left, _, right, _ in boxes)
            if width < page_width * 0.55:
                continue
            text = [_layout_line_text(line) for line in lines]
            for index, (before, after) in enumerate(zip(text, text[1:])):
                positions = pairs.get((before, after))
                if not positions or len(positions) != 1:
                    continue
                position, = positions
                if position in measured:
                    continuations.discard(position)
                    continue
                measured.add(position)
                x, y, right, bottom = boxes[index]
                next_x, next_y, _, next_bottom = boxes[index + 1]
                line_height, next_height = bottom - y, next_bottom - next_y
                wrap = abs(x - next_x) <= 0.5 and next_y >= bottom
                if (join_instructions and -0.5 <= next_x - x <= 2 * line_height
                        and next_y >= bottom - 0.1 * line_height and not before.endswith((".", "!", "?", ":"))
                        and not _PRINTED_CAPTION.fullmatch(before)):
                    wrap = True
                if (wrap and right - x >= width * 0.92 and abs(line_height - next_height) <= 0.1 * line_height
                        and next_y - bottom <= 0.3 * line_height):
                    continuations.add(position)
    except (KeyError, ValueError):
        return []
    return sorted(continuations)


_QUOTED_TAIL = re.compile(r"[A-Z][a-z]+”[.!?,;:]?")
_NUMBERED_LINE = re.compile(r"^\d+[.)]\s+")


def _soft_wrap_candidate(lines, segments, index, joined):
    before, after = lines[index - 1], lines[index]
    previous, tail = segments[index - 1], segments[index]
    if (previous.get("kind") not in ("text", "note") or tail.get("kind") != "text" or tail.get("text") != after
            or _STRUCTURED_LINE.match(after) or _PRINTED_CAPTION.fullmatch(before) or _DASH_CAPTION.fullmatch(before)
            or not before[-1].isalnum()):
        return False
    if _QUOTED_TAIL.fullmatch(after):
        return before.count("“") == before.count("”") + 1 and before.rfind("“") > before.rfind("”")
    if after[0].islower():
        # A note loses its prefix during segmentation. Use the measured line
        # to identify it, and leave the label on the original segment.
        if _NUMBERED_LINE.match(before) or (_HEADER_NOTICE.match(before) and before.split()[0].endswith(":")):
            return True
        return (before.startswith("“") and "”" in before and before.count("“") == before.count("”")
                and after.endswith(").") and "(" in before)
    if after.startswith("“") and "”" in after and after.count("“") == after.count("”"):
        return not _STRUCTURED_LINE.match(before)
    # A second wrap can finish a named procedure in a numbered instruction.
    return (index - 1 in joined and _NUMBERED_LINE.match(lines[index - 2])
            and re.fullmatch(r"[A-Z][a-z]+ [A-Z][a-z]+\.", after))


def native_pdf_soft_wraps(layout, text, segments, continuations):
    """Recover tightly aligned continuations missed by the full-width paragraph pass."""
    if layout is None or len(segments) < 2:
        return []
    lines = text.splitlines()
    if len(lines) != len(segments) or any(not line.strip() for line in lines):
        return []
    joined = set(continuations)
    pairs = {}
    for index in range(1, len(lines)):
        if index not in joined and _soft_wrap_candidate(lines, segments, index, joined):
            pairs.setdefault((lines[index - 1], lines[index]), []).append(index)
    if not pairs:
        return []

    try:
        page_width = float(layout.attrib["width"])
        if not math.isfinite(page_width) or page_width <= 0:
            return []
        groups = [
            [(_layout_line_text(line), _rectangle(line.attrib[k] for k in ("xMin", "yMin", "xMax", "yMax")))
             for line in block.findall("{*}line")]
            for block in layout.findall(".//{*}block")
        ]
    except (KeyError, ValueError):
        return []

    # A PDF text stream can combine two columns on one baseline. Accept
    # the right-hand fragment only when both runs reproduce the full line.
    combined = {}
    for row in _visual_rows(line for group in groups for line in group):
        if len(row) != 2:
            continue
        (prefix, left), (suffix, right) = sorted(row, key=lambda line: line[1][0])
        if (left[2] < right[0] and abs(left[1] - right[1]) <= 0.5 and abs(left[3] - right[3]) <= 0.5
                and "“" in suffix):
            combined[suffix, right] = prefix + " " + suffix

    seen = set()
    wraps = set()
    for group in groups:
        if len(group) < 2:
            continue
        width = max(box[2] - box[0] for _, box in group)
        for (before, box), (after, following) in zip(group, group[1:]):
            quoted = _QUOTED_TAIL.fullmatch(after)
            if quoted:
                before = combined.get((before, box), before)
            positions = pairs.get((before, after))
            if not positions or len(positions) != 1:
                continue
            position, = positions
            if position in seen:
                wraps.discard(position)
                continue
            seen.add(position)
            x, y, right, bottom = box
            next_x, next_y, next_right, next_bottom = following
            height = bottom - y
            if (abs(next_x - x) > 0.5 or abs(next_bottom - next_y - height) > 0.1 * height
                    or not 0 <= next_y - bottom <= 0.1 * height):
                continue
            minimum = (max(page_width * 0.25, 2 * (next_right - next_x)) if quoted
                       else max(page_width * 0.55, width * 0.8))
            if right - x >= minimum:
                wraps.add(position)
    return sorted(wraps)


NATIVE_WIRING_KEY = "native-wiring"
AXIS_WIRING_KEY = "native-axis-wiring"
PIN_LABEL_KEY = "native-wiring-pin-labels"
GROUPED_WIRE_KEY = "native-wiring-grouped-conductors"
GROUPED_PIN_KEY = "native-wiring-grouped-pin-labels"
CONNECTOR_PATH_KEY = "native-wiring-connector-paths"
CONNECTOR_PIN_KEY = "native-wiring-connector-pin-labels"
FILLED_TERMINAL_KEY = "native-wiring-filled-terminals"
TERMINAL_LABEL_KEY = "native-wiring-terminal-labels"
PAIRED_HOUSING_KEY = "native-wiring-paired-housings"


def _connector_outline(commands, points, close_at):
    """Recognize a single rectangular perimeter, including PDF close-and-stroke."""
    if close_at is not None and close_at != len(commands):
        return False
    if commands == [b"m", b"l", b"l", b"l", b"l"] and points[0] == points[-1]:
        points = points[:-1]
    elif commands != [b"m", b"l", b"l", b"l"] or close_at is None:
        return False
    # Opposite corners must be diagonal. A crossed path can have exactly
    # the same bounds and vertices as a rectangle.
    (x, y), second, (u, v), fourth = points
    return x != u and y != v and {second, fourth} == {(x, v), (u, y)}


def _wiring_stroke(commands, points, box):
    if commands == [b"re"]:
        return "housing"
    if commands == [b"m", b"l"] and box[1] == box[3]:
        return "wire"
    # A supplier may use several consecutive line-to operations for a
    # single wire. A fresh move, bend or reversal cannot prove continuity.
    if ((box[0] == box[2] or box[1] == box[3]) and 2 <= len(commands) <= 33
            and commands[0] == b"m" and all(op == b"l" for op in commands[1:])
            and len(points) == len(commands)):
        ordered = points if points[0] < points[-1] else points[::-1]
        if all(start < end for start, end in zip(ordered, ordered[1:])):
            return "axis-wire"
    # Four cubic arcs must close at the same cardinal points touched by
    # the conductors. A curve's control box alone cannot prove a contact.
    if commands != [b"m", b"c", b"c", b"c", b"c"] or points[0] != points[-1]:
        return None
    x0, y0, x1, y1 = box
    x, y = (x0 + x1) / 2, (y0 + y1) / 2
    if x0 < x1 and y0 < y1 and set(points[::3]) == {(x0, y), (x1, y), (x, y0), (x, y1)}:
        return "terminal"
    return None


def _wired_housings(paths, kinds):
    """Prove every painted path belongs to a pair of aligned connectors."""
    if "axis-wire" in kinds:
        kinds = ["wire" if kind == "axis-wire" else kind for kind in kinds]
    if None in kinds or kinds.count("housing") != 2 or not 2 <= kinds.count("wire") <= 32:
        return False
    # Match along and across the wire axis. The crop always uses the
    # original page coordinates, even for a top-to-bottom harness.
    first_wire = paths[kinds.index("wire")]
    if first_wire[0] == first_wire[2]:
        paths = [(y0, x0, y1, x1) for x0, y0, x1, y1 in paths]
    frames = sorted(box for box, kind in zip(paths, kinds) if kind == "housing")
    left, right = frames
    if (left[2] >= right[0] or left[1] != right[1] or left[3] != right[3]
            or any(min(x1 - x0, y1 - y0) < 64 for x0, y0, x1, y1 in frames)):
        return False
    terminals = [box for box, kind in zip(paths, kinds) if kind == "terminal"]
    wires = sorted((box for box, kind in zip(paths, kinds) if kind == "wire"), key=lambda box: box[1])
    if len(terminals) != len(wires) * 2:
        return False

    def pins_in(frame):
        return sorted((box for box in terminals if _contains_figure(frame, box)), key=lambda box: box[1])

    left_pins, right_pins = pins_in(left), pins_in(right)
    for pins in (left_pins, right_pins):
        if len(pins) != len(wires) or any(a[3] >= b[1] for a, b in zip(pins, pins[1:])):
            return False
    for start, end, wire in zip(left_pins, right_pins, wires):
        row = (start[1] + start[3]) / 2
        if row != (end[1] + end[3]) / 2 or wire != (start[2], row, end[0], row):
            return False
    return True


_PIN_CODE = re.compile(r"[A-Z]?[0-9]{1,3}[A-Z]?")
# Only native diagrams can prove which terminal a hyphenated label identifies.
_HYPHENATED_PIN = re.compile(r"[A-Z]-[0-9]{1,3}")


def _pin_labels_match(paths, kinds, labels, height):
    """Match a short identifier inside a housing to one distinct pin on its axis."""
    frames = [box for box, kind in zip(paths, kinds) if kind == "housing"]
    terminals = [box for box, kind in zip(paths, kinds) if kind == "terminal"]
    if len(labels) > len(terminals):
        return False
    # Horizontal wires align with rows of pins, vertical wires with columns.
    axis = 0 if frames[0][0] == frames[1][0] else 1
    used = set()
    for code, (left, top, right, bottom) in labels:
        if not (_PIN_CODE.fullmatch(code) or _HYPHENATED_PIN.fullmatch(code)):
            return False
        box = left, height - bottom, right, height - top
        center = (box[axis] + box[axis + 2]) / 2
        matches = [
            pin for frame in frames if _contains_figure(frame, box)
            for pin in terminals if _contains_figure(frame, pin) and pin[axis] <= center <= pin[axis + 2]
        ]
        if len(matches) != 1 or matches[0] in used:
            return False
        used.add(matches[0])
    return True


def _path_points(op, args, matrix):
    sx, _, _, sy, tx, ty = matrix
    coords = list(map(float, args))
    if op == b"re":
        coords[2] += coords[0]
        coords[3] += coords[1]
    return [(sx * x + tx, sy * y + ty) for x, y in zip(coords[::2], coords[1::2])]


def _native_drawing(page, media, lines):
    """Recognize one isolated drawing on a page without bitmap objects.

    A connector face, for example, has several curved terminals inside a
    housing. Reject disconnected artwork, straight table rules, clips and
    visibility effects. Use path bounds only to locate the crop. Poppler
    paints the original page, including the supplier's strokes and colors.
    """
    if page.get("/Annots") or page.get("/Group"):
        return {}
    paths = []
    points = []
    commands = []
    kinds = []
    wire_groups = []
    housing_pairs = []
    connector_paths = False
    filled_terminals = False
    close_at = None
    solid_strokes = True
    curved = False
    curves = 0

    def visit(op, args, matrix, _text_matrix):
        nonlocal curved, curves, solid_strokes, close_at, connector_paths, filled_terminals
        # Limit the pair fallback to solid, visible gray or RGB strokes.
        if (op in {b"CS", b"SC", b"K"} or (op == b"d" and args[0])
                or (op in {b"G", b"RG"} and min(map(float, args)) > 0.95)):
            solid_strokes = False
        if op in _AMBIGUOUS_OPERATORS or op in {b"Do", b"sh", b"scn", b"SCN"}:
            raise ValueError("unsupported native PDF artwork")
        if op in {b"h", b"s"}:
            # Keep close operators out of the legacy stroke classifiers.
            close_at = len(commands) if close_at is None else -1
        if op in _PATH_BUILDERS and op != b"h":
            if not _upright_matrix(matrix) or len(points) > 4096:
                raise ValueError("ambiguous native PDF path")
            points.extend(_path_points(op, args, matrix))
            commands.append(op)
            curved |= op in {b"c", b"v", b"y"}
        elif op in _PATH_PAINTS or op == b"n":
            if points and op != b"n":
                if len(paths) >= 1024:
                    raise ValueError("too many native PDF paths")
                xs, ys = zip(*points)
                paths.append((min(xs), min(ys), max(xs), max(ys)))
                curves += int(curved)
                kind = _wiring_stroke(commands, points, paths[-1]) if op == b"S" else None
                # Fill-and-stroke is safe only for an already closed four-arc
                # terminal. Each arc must join adjacent cardinal points.
                if (op in {b"B", b"B*", b"b", b"b*"} and close_at in (None, len(commands))
                        and _wiring_stroke(commands, points, paths[-1]) == "terminal"
                        and all(x != u and y != v for (x, y), (u, v) in zip(points[::3], points[3::3]))):
                    kind = "terminal"
                    filled_terminals = True
                if kind is None and op in {b"S", b"s"} and _connector_outline(commands, points, close_at):
                    kind = "housing"
                    connector_paths = True
                kinds.append(kind)
                if op == b"S" and close_at is None and commands == [b"re", b"re"]:
                    housing_pairs.append((len(paths) - 1, tuple(points)))
                if (op == b"S" and 4 <= len(commands) <= 64 and len(wire_groups) < 16
                        and commands == [b"m", b"l"] * (len(commands) // 2)):
                    wires = [(min(x, u), min(y, v), max(x, u), max(y, v))
                             for (x, y), (u, v) in zip(points[::2], points[1::2])]
                    wire_groups.append((len(paths) - 1, wires))
            commands.clear()
            points.clear()
            close_at = None
            curved = False

    page.extract_text(visitor_operand_before=visit)
    if curves < 2 or len(paths) < 3:
        return {}
    frame = max(paths, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
    left, bottom, right, top = frame
    single_frame = min(right - left, top - bottom) >= 64 and all(
        x1 >= left and x0 <= right and y1 >= bottom and y0 <= top for x0, y0, x1, y1 in paths
    )
    # Leave room for stroke widths on every edge.
    x0, y0, x1, y1 = zip(*paths)
    left, bottom, right, top = _rectangle((min(x0) - 4, min(y0) - 4, max(x1) + 4, max(y1) + 4))
    height = media[3]
    if not _contains_figure(media, (left, bottom, right, top)):
        return {}
    crop = left, height - top, right, height - bottom
    labels = [line for line in lines if _contains_figure(crop, line[1])]
    # A single stroke can paint both housings. Its combined bounds already
    # produce the original unlabelled crop, but cannot locate individual pins.
    paired_housings = bool(labels) and len(housing_pairs) == 1
    if single_frame and not paired_housings and not (labels and wire_groups):
        return {"native-drawing": crop}
    if paired_housings:
        index, (first_start, first_end, second_start, second_end) = housing_pairs[0]
        paths[index] = _rectangle((*first_start, *first_end))
        kinds[index] = "housing"
        # Append the second housing so grouped wire indices stay valid.
        paths.append(_rectangle((*second_start, *second_end)))
        kinds.append("housing")
    # The bounds of multiple conductors painted together can be wider
    # but thinner than a housing. Verify each move/line as a complete
    # wire, using the actual connector rectangles as the two frames.
    if wire_groups:
        for index, wires in reversed(wire_groups):
            paths[index:index + 1] = wires
            kinds[index:index + 1] = ["wire"] * len(wires)
    if not solid_strokes or not _wired_housings(paths, kinds):
        return {}
    if labels and not _pin_labels_match(paths, kinds, labels, height):
        return {}
    if paired_housings:
        return {PAIRED_HOUSING_KEY: crop}
    if filled_terminals or any(_HYPHENATED_PIN.fullmatch(code) for code, _ in labels):
        return {TERMINAL_LABEL_KEY if labels else FILLED_TERMINAL_KEY: crop}
    if connector_paths:
        return {CONNECTOR_PIN_KEY if labels else CONNECTOR_PATH_KEY: crop}
    if labels:
        return {GROUPED_PIN_KEY if wire_groups else PIN_LABEL_KEY: crop}
    if wire_groups:
        return {GROUPED_WIRE_KEY: crop}
    return {AXIS_WIRING_KEY if "axis-wire" in kinds else NATIVE_WIRING_KEY: crop}


_CROP_SCALE = 3


def _complete_drawing_crop(png, box, labels):
    """Verify visible ink with whitespace on all edges of the rendered crop."""
    from io import BytesIO
    from PIL import Image, ImageChops

    with Image.open(BytesIO(png)) as image:
        ink = ImageChops.difference(image, Image.new(image.mode, image.size, "white"))
        bounds = ink.getbbox()
        if (bounds is None or bounds[0] < 2 or bounds[1] < 2
                or bounds[2] > image.width - 2 or bounds[3] > image.height - 2):
            return False
        # Invisible PDF text must never replace the only copy of a pin ID.
        x = math.floor(box[0] * _CROP_SCALE)
        y = math.floor(box[1] * _CROP_SCALE)
        for _, (left, top, right, bottom) in labels:
            region = (math.floor(left * _CROP_SCALE) - x, math.floor(top * _CROP_SCALE) - y,
                      math.ceil(right * _CROP_SCALE) - x, math.ceil(bottom * _CROP_SCALE) - y)
            if ink.crop(region).getbbox() is None:
                return False
        return True


def _record_figure_marks(points, padding, clip, height, figures, marked, ambiguous):
    # Include curve controls and stroke width. A path that crosses the
    # picture edge may point to content outside the proposed crop.
    xs, ys = zip(*points)
    left, right = min(xs) - padding, max(xs) + padding
    bottom, top = min(ys) - padding, max(ys) + padding
    visible = clip and _contains_figure(clip, (left, bottom, right, top))
    bounds = left, height - top, right, height - bottom
    for key, box in figures.items():
        if right <= box[0] or bounds[3] <= box[1] or left >= box[2] or bounds[1] >= box[3]:
            continue
        if visible and _contains_figure(box, bounds):
            marked.add(key)
        else:
            ambiguous.add(key)


def _drawn_figures(page, layout, keys, lines, marked):
    """Measure direct, upright images in the same top-down space as Poppler."""
    media = _rectangle(page.mediabox)
    width, height = media[2:]
    if (page.rotation or page.user_unit != 1 or media[:2] != (0, 0)
            or _rectangle(page.cropbox) != media or len(keys) > 32
            or (float(layout.attrib["width"]), float(layout.attrib["height"])) != (width, height)):
        return {}
    if not keys:
        return _native_drawing(page, media, lines)
    for key in keys:
        if key in (getattr(page, "inline_images", None) or ()):
            continue
        image = page["/Resources"]["/XObject"][key]
        if image.get("/Subtype") != "/Image" or any(key in image for key in ("/Mask", "/SMask", "/ImageMask", "/OC")):
            return {}

    figures = {}
    clips = [media]
    widths = [1.0]
    path = []
    points = []
    ambiguous = set()
    invalid_mark = False

    def visit(op, args, matrix, _text_matrix):
        nonlocal invalid_mark
        if op in {b"gs", b"BDC", b"INLINE IMAGE"} or (op == b"Tr" and int(args[0]) not in (0, 1, 2)):
            raise ValueError("unsupported PDF visibility")
        if op == b"q":
            clips.append(clips[-1])
            widths.append(widths[-1])
        elif op == b"Q":
            clips.pop()
            widths.pop()
        elif op == b"w":
            widths[-1] = float(args[0])
        elif op in _PATH_BUILDERS:
            # Only paths drawn after an image can mark that image. Keep
            # these points separate from the much stricter clip geometry.
            if marked is not None and figures and op != b"h" and not invalid_mark:
                invalid_mark = not _upright_matrix(matrix) or len(points) > 4096
                if not invalid_mark:
                    points.extend(_path_points(op, args, matrix))
            # A generated PDF often clips every drawing to its own rectangle.
            # Other clip shapes must never authorize a cropped picture.
            if len(path) >= 5 or op == b"h":
                return
            a, b, c, d, x, y = map(float, matrix)
            if b or c or op not in {b"re", b"m", b"l"}:
                path.append(None)
                return
            left, bottom = x + a * float(args[0]), y + d * float(args[1])
            path.append((left, bottom))
            if op == b"re":
                right, top = left + a * float(args[2]), bottom + d * float(args[3])
                path.extend([(right, bottom), (right, top), (left, top)])
        elif op in {b"W", b"W*"}:
            if (len(path) != 4 or None in path or len(set(path)) != 4 or clips[-1] is None
                    or any(x != u and y != v for (x, y), (u, v) in zip(path, path[1:] + path[:1]))):
                clips[-1] = None
            else:
                xs, ys = zip(*path)
                left, bottom, right, top = clips[-1]
                clips[-1] = (max(left, min(xs)), max(bottom, min(ys)), min(right, max(xs)), min(top, max(ys)))
        elif op == b"n" or op in _PATH_PAINTS:
            if (points or invalid_mark) and op != b"n":
                if (invalid_mark or not _upright_matrix(matrix) or not math.isfinite(widths[-1]) or widths[-1] < 0
                        or not all(math.isfinite(v) for point in points for v in point)):
                    ambiguous.update(figures)
                else:
                    padding = 0 if op in (b"f", b"F", b"f*") else max(matrix[0], matrix[3]) * widths[-1] / 2
                    _record_figure_marks(points, padding, clips[-1], height, figures, marked, ambiguous)
            invalid_mark = False
            points.clear()
            path.clear()
        elif op == b"Do":
            key, = args
            if key in figures or key not in keys or not _upright_matrix(matrix):
                raise ValueError("ambiguous image placement")
            w, _, _, h, left, bottom = matrix
            box = _rectangle((left, bottom, left + w, bottom + h))
            if (min(w, h) < 64 or clips[-1] is None or not _contains_figure(clips[-1], box, rounding=0.001)
                    or not _links_clear_of_figure(page, box)):
                raise ValueError("cropped or obscured figure")
            figures[key] = (left, height - bottom - h, left + w, height - bottom)

    _visit_figure_operators(page, visit)
    if marked is not None:
        marked.difference_update(ambiguous)
    return figures if len(clips) == 1 and figures.keys() == set(keys) else {}


def _render_labelled_crop(payload, page_number, box):
    # Include arrows, circles and text painted over an embedded picture.
    # Crop in the renderer so a large page never creates an unbounded raster.
    left, top, right, bottom = box
    scale = _CROP_SCALE
    x, y = math.floor(left * scale), math.floor(top * scale)
    w, h = math.ceil(right * scale) - x, math.ceil(bottom * scale) - y
    if w * h > 4_000_000:
        return None
    return subprocess.run(
        ["pdftoppm", "-f", str(page_number), "-l", str(page_number), "-singlefile", "-png",
         "-r", str(scale * 72), "-x", str(x), "-y", str(y), "-W", str(w), "-H", str(h), "-"],
        input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True,
    ).stdout


_PRINTED_CAPTION = re.compile(r"Fig(?:ure)?\.?\s+(\d{1,5}[a-z]?)(?:[.:](?:\s+.{1,150})?)?", re.I)
_DASH_CAPTION = re.compile(r"Fig(?:ure)?\.?\s+([0-9]{1,5}[a-z]?)\s+[-–—]\s+(.{1,150})", re.I)


class _CaptionInstruction(NamedTuple):
    above: bool
    paired_action: bool


class _FigureSlot(NamedTuple):
    gap: int
    caption_lines: tuple[int, ...]
    overlays: tuple[int, ...]
    crop: bytes | None
    marked_labels: bool = False
    caption_pair: bool = False
    dash_caption: bool = False
    instruction: _CaptionInstruction | None = None


def _visual_rows(items):
    """Group top edges within two points of the row's first edge, without drift."""
    rows = []
    for key, box in sorted(items, key=lambda entry: entry[1][1]):
        if not rows or box[1] - row_top > 2:
            row_top = box[1]
            rows.append([])
        rows[-1].append((key, box))
    for row in rows:
        row.sort(key=lambda entry: entry[1][0])
    return rows


_CAPTION_INSTRUCTION = re.compile(
    r"^(?:do|don't|never|always|avoid|keep|ensure|make sure|remove|replace|take|lift|inspect|check|"
    r"connect|reconnect|disconnect|attach|detach|install|fit|seat|tighten|loosen|open|close|turn|"
    r"switch|start|stop|use|apply|verify|refer|see)\b", re.I,
)


_PAIRED_ACTION = re.compile(r"^(?:(?:reinstall|refit)\b|(?:warning|caution|danger|important|notice):)", re.I)

# A service verb alone can name a part or a position ("check valve", "refit
# position"). Require an explicit object before splitting a printed label.
_SINGLE_CAPTION_COMMAND = re.compile(
    r"^(?:remove|replace|install|reinstall|fit|refit|attach|detach|connect|reconnect|disconnect|"
    r"tighten|loosen|inspect|check|lift|lower|open|close|release|insert|secure|align|clean) "
    r"(?:the|a|an|both|each|all|this|that|these|those) \w", re.I,
)


def single_caption_action(lines):
    """Keep the printed figure label while returning the command to its own row."""
    if len(lines) == 2 and _SINGLE_CAPTION_COMMAND.match(lines[1]):
        return lines[0], lines[1]
    caption = " ".join(lines)
    if match := _DASH_CAPTION.fullmatch(caption):
        action = match[2]
    elif match := _PRINTED_CAPTION.fullmatch(caption):
        action = caption[match.end(1):].lstrip(".: ")
    else:
        return None
    if _SINGLE_CAPTION_COMMAND.match(action):
        return caption[:match.end(1)], action
    return None


def _wrapped_caption_lines(layout, *, keep_paired_actions=False):
    """Find centered continuations, tracking instructions separately for picture rows."""
    wraps = {}
    actions = set()
    for block in layout.findall(".//{*}block"):
        lines = block.findall("{*}line")
        if len(lines) != 2:
            continue
        first, second = map(_layout_line_text, lines)
        if (not _PRINTED_CAPTION.fullmatch(first) or not _PRINTED_CAPTION.fullmatch(first + " " + second)
                or first.endswith((".", "!", "?"))):
            continue
        # A standalone command can prove its column without becoming part
        # of the caption. Preserve the old rules for single figures and replay.
        continuation = (second[:1].islower() and not second.endswith((".", "!", "?"))
                        and not _STRUCTURED_LINE.match(second) and not _CAPTION_INSTRUCTION.match(second))
        action = keep_paired_actions and " " in second and (
            _PAIRED_ACTION.match(second) or _CAPTION_INSTRUCTION.match(second)
            or (not continuation and not _STRUCTURED_LINE.match(second) and _CAPTION_PROSE.search(second))
        )
        if not (continuation or action):
            continue
        head, tail = [_rectangle(line.attrib[axis] for axis in ("xMin", "yMin", "xMax", "yMax"))
                      for line in lines]
        height = head[3] - head[1]
        center = (head[0] + head[2]) / 2
        if (0 <= tail[1] - head[3] <= height / 2 and abs(tail[3] - tail[1] - height) <= 0.5
                and abs(center - (tail[0] + tail[2]) / 2) <= 2):
            wraps[(first, head)] = (second, tail)
            if action:
                actions.add((second, tail))
    return wraps, actions


_CAPTION_PROSE = re.compile(
    r"^(?:press|push|pull|rotate|hold|slide|release|insert|torque|adjust|measure|clean|repeat|"
    r"drain|fill|bleed|flush|place|position|set|wear|wait|support|raise|lower|unplug|plug|"
    r"secure|lock|unlock|isolate|align|discard|lubricate|wipe|test|confirm|"
    r"then|if|when|while|once|before|after)\b|\b(?:must|should|shall)\b", re.I,
)


def _descriptive_caption(description):
    return (description[0].isalpha() and not _STRUCTURED_LINE.match(description)
            and not _CAPTION_INSTRUCTION.match(description) and not _CAPTION_PROSE.search(description)
            and not re.search(r"[.!?;]\s|\bfig(?:ure)?\.?\s*#?\s*\d", description, re.I))


def _dash_caption_labels(source, layout, *, pair=False):
    """Require isolated descriptions for every label in a dash or mixed pair."""
    labels = {}
    dashed = False
    expected = 2 if pair else 1
    for text in source:
        if match := _DASH_CAPTION.fullmatch(text):
            dashed = True
            description = match[2]
        elif pair and (match := _PRINTED_CAPTION.fullmatch(text)):
            description = text[match.end(1):].lstrip(".: ")
        else:
            continue
        if text in labels or len(labels) == expected:
            return {}
        if description and (not _descriptive_caption(description) or pair and _PAIRED_ACTION.match(description)):
            return {}
        labels[text] = match[1].lower().lstrip("0")
    if not dashed or len(labels) != expected:
        return {}
    isolated = set()
    for block in layout.findall(".//{*}block"):
        lines = block.findall("{*}line")
        if len(lines) == 1:
            isolated.add(_layout_line_text(lines[0]))
    return labels if labels.keys() <= isolated else {}


def _single_wrapped_caption(layout, lines, rows, segments, picture, gap):
    """Only combine a unique, centered two-line caption touching the picture's gap."""
    heads = [i for i, (text, _) in enumerate(lines) if _PRINTED_CAPTION.fullmatch(text)]
    if len(heads) != 1:
        return ()
    index, = heads
    if index not in (gap - 2, gap) or index + 1 >= len(lines):
        return ()
    wraps, _ = _wrapped_caption_lines(layout)
    if wraps.get(lines[index]) != lines[index + 1]:
        return ()
    tail, bounds = lines[index + 1]
    if _CAPTION_PROSE.search(tail):
        return ()
    first, second = rows[index], rows[index + 1]
    if second != first + 1 or any(
        segments[rows[i]].get("kind") != "text" or segments[rows[i]].get("text") != lines[i][0]
        for i in (index, index + 1)
    ):
        return ()
    left, top, right, bottom = picture
    head = lines[index][1]
    if ((index and lines[index - 1][1][3] > head[1])
            or (index + 2 < len(lines) and lines[index + 2][1][1] < bounds[3])):
        return ()
    distance = top - bounds[3] if index < gap else head[1] - bottom
    if not 0 <= distance <= 2 * (head[3] - head[1]):
        return ()
    center = (left + right) / 2
    for x0, _, x1, _ in (head, bounds):
        if not left <= x0 < x1 <= right or abs((x0 + x1) / 2 - center) > 2:
            return ()
    return first, second


def _rowwise_caption_tails(labels, wraps, source):
    """Match a contiguous row of caption heads followed by its measured second lines."""
    if len(labels) < 2 or any(label not in wraps for label in labels):
        return {}
    heads = {text for text, _ in labels}
    start = next((i for i, line in enumerate(source) if line in heads), len(source))
    split = start + len(labels)
    if set(source[start:split]) != heads:
        return {}

    # The two rows may be painted in opposite directions. Match by the
    # measured text and consume each occurrence once, including repeated warnings.
    positions = {}
    for index, line in enumerate(source[split:split + len(labels)], split):
        positions.setdefault(line, []).append(index)
    tails = {}
    for label in labels:
        text, _ = wraps[label]
        if not positions.get(text):
            return {}
        tails[label[0]] = positions[text].pop()
    return tails


def _paired_captions(lines, source, segments, figures, wraps, actions=(), *, keep_rowwise_captions=False,
                     dash_labels=None):
    """Match printed captions to rows of pictures, independently of PDF paint order."""
    labels, prose = [], []
    continuations = set(wraps.values())
    numbers = set()
    for text, box in lines:
        if dash_labels and text in dash_labels:
            labels.append((text, box))
            numbers.add(dash_labels[text])
        elif match := _PRINTED_CAPTION.fullmatch(text):
            labels.append((text, box))
            numbers.add(match[1].lower())
        elif (text, box) not in continuations:
            prose.append((text, box))
    if len(labels) != len(figures) or len(numbers) != len(labels):
        return None

    picture_rows = _visual_rows(figures.items())
    label_rows = _visual_rows(labels)
    if len(picture_rows) == len(figures) or len(picture_rows) != len(label_rows):
        return None

    captions = {}
    instructions = {}
    bands = []
    for pictures, labels in zip(picture_rows, label_rows):
        if len(pictures) != len(labels):
            return None
        if any(left[2] > right[0] for (_, left), (_, right) in zip(pictures, pictures[1:])):
            return None
        top = min(box[1] for _, box in pictures)
        bottom = max(box[3] for _, box in pictures)
        above = labels[0][1][3] <= top
        tails = _rowwise_caption_tails(labels, wraps, source) if keep_rowwise_captions else {}
        for (key, picture), (text, bounds) in zip(pictures, labels):
            # The entire caption must fit under or over just its own picture.
            if source.count(text) != 1:
                return None
            index = source.index(text)
            if segments[index].get("text") != text:
                return None
            x0, y0, x1, y1 = bounds
            line_height = y1 - y0
            if dash_labels and (segments[index].get("kind") != "text"
                                or abs((x0 + x1) / 2 - (picture[0] + picture[2]) / 2) > 2):
                return None
            captions[key] = (index,)
            if continuation := wraps.get((text, bounds)):
                tail, (left, _, right, y1) = continuation
                next_index = tails.get(text, index + 1)
                if (next_index >= len(source) or source[next_index] != tail
                        or segments[next_index].get("kind") != "text" or segments[next_index].get("text") != tail):
                    return None
                captions[key] = (index, next_index)
                # Preserve the measured pair even if the second line is an
                # instruction. Rejecting the wrap loses the picture's column.
                action = continuation in actions
                if action or _CAPTION_PROSE.search(tail):
                    instructions[key] = _CaptionInstruction(above, action)
                x0, x1 = min(x0, left), max(x1, right)
            distance = picture[1] - y1 if above else y0 - picture[3]
            if not (picture[0] <= x0 < x1 <= picture[2] and 0 <= distance <= 2 * line_height):
                return None
            top, bottom = min(top, y0), max(bottom, y1)
        if bands and top < bands[-1][1]:
            return None
        bands.append((top, bottom))

    # Keep all prose in source order and clear of every figure/caption band.
    prose.sort(key=lambda item: item[1][1])
    consumed = {i for indices in captions.values() for i in indices}
    rows = [i for i in range(len(source)) if i not in consumed]
    if ([source[i] for i in rows] != [line for line, _ in prose]
            or any(box[1] < bottom and box[3] > top for _, box in prose for top, bottom in bands)
            or any(a[1][3] > b[1][1] for a, b in zip(prose, prose[1:]))):
        return None
    return captions, prose, rows, instructions


def _figure_text_rows(lines, source, figures, native, *, match_labels):
    """Keep each prose line's source index when labels are part of the drawing."""
    overlays = []
    ordered = lines
    if len(figures) == 1:
        box, = figures.values()
        overlays = [line for line in lines if _contains_figure(box, line[1])]
        lines = [line for line in lines if not _contains_figure(box, line[1])]
    if match_labels:
        # Poppler groups pins visually. A PDF can paint them between
        # instructions or after the final paragraph, in either axis order.
        ordered = lines
        codes = [s for s, _ in overlays]
        names = set(codes)
        consumed = tuple(i for i, s in enumerate(source) if s in names)
        if sorted(source[i] for i in consumed) != sorted(codes):
            raise ValueError("ambiguous wiring labels")
        rows = [i for i, s in enumerate(source) if s not in names]
    else:
        # Embedded pictures can carry short callouts painted after all prose.
        if overlays and (native or len(overlays) > 32 or any(not re.fullmatch(r"[0-9A-Z]{1,3}", s) for s, _ in overlays)):
            raise ValueError("unproven PDF overlay")
        rows = range(len(lines))
        consumed = tuple(range(len(lines), len(source)))
        if source[len(lines):] != [s for s, _ in overlays]:
            raise ValueError("unmatched callouts")
    if any(a[1][1] >= b[1][1] for a, b in zip(ordered, ordered[1:])) or [source[i] for i in rows] != [s for s, _ in lines]:
        raise ValueError("ambiguous PDF reading order")
    return lines, rows, overlays, consumed


def _distinct_pin_labels(overlays):
    """Only consume short, non-overlapping pin identifiers on a marked picture."""
    if not 1 <= len(overlays) <= 64:
        return False
    for index, (code, (left, top, right, bottom)) in enumerate(overlays):
        if not _PIN_CODE.fullmatch(code):
            return False
        if any(left < x1 and top < y1 and right > x0 and bottom > y0
               for _, (x0, y0, x1, y1) in overlays[:index]):
            return False
    return True


def measured_figure_slots(
    page, layout, text, segments, keys, *, payload, page_number, keep_pdf_wiring=True, keep_axis_wiring=True,
    keep_single_captions=True, keep_dash_captions=True, keep_paired_actions=True, keep_rowwise_captions=True,
    keep_paired_dash_captions=True,
    keep_pin_labels=True, keep_figure_marks=True, keep_marked_labels=True, keep_caption_pairs=True,
    keep_wrapped_captions=True, keep_grouped_wires=True, keep_connector_paths=True, keep_wiring_terminals=True,
    keep_paired_housings=True,
):
    """Map measured diagrams to paragraph gaps, including rows of adjacent pictures."""
    source = text.splitlines()
    if layout is None or len(keys) > 32 or len(segments) != len(source):
        return {}
    native = not keys
    try:
        # Try established placements before considering a dash caption.
        dash_labels = {}
        if len(keys) <= 1:
            printed = sum(bool(_PRINTED_CAPTION.fullmatch(line)) for line in source)
            if keep_dash_captions and not printed:
                dash_labels = _dash_caption_labels(source, layout)
            if native and printed != 1 and not dash_labels:
                return {}
        lines = [(_layout_line_text(line), _rectangle(line.attrib[axis] for axis in ("xMin", "yMin", "xMax", "yMax")))
                 for line in layout.findall(".//{*}line")]
        marked = set()
        figures = _drawn_figures(page, layout, keys, lines, marked if keep_figure_marks else None)
        if not figures:
            return {}
        paired_housings = native and PAIRED_HOUSING_KEY in figures
        if paired_housings and not keep_paired_housings:
            return {}
        terminal_layout = paired_housings or (native and (FILLED_TERMINAL_KEY in figures or TERMINAL_LABEL_KEY in figures))
        if terminal_layout and not keep_wiring_terminals:
            return {}
        connector_paths = native and (CONNECTOR_PATH_KEY in figures or CONNECTOR_PIN_KEY in figures)
        if (terminal_layout or connector_paths) and not keep_connector_paths:
            return {}
        grouped = native and (GROUPED_WIRE_KEY in figures or GROUPED_PIN_KEY in figures)
        if (grouped or connector_paths or terminal_layout) and not (
            keep_pdf_wiring and keep_axis_wiring and keep_grouped_wires
        ):
            return {}
        pins = native and any(key in figures for key in (
            PIN_LABEL_KEY, GROUPED_PIN_KEY, CONNECTOR_PIN_KEY, TERMINAL_LABEL_KEY, PAIRED_HOUSING_KEY,
        ))
        if pins and not (keep_pdf_wiring and keep_axis_wiring and keep_pin_labels):
            return {}
        if native and (NATIVE_WIRING_KEY in figures or AXIS_WIRING_KEY in figures):
            if not keep_pdf_wiring or (AXIS_WIRING_KEY in figures and not keep_axis_wiring):
                return {}
        marked_labels = False
        paired = None
        if keep_caption_pairs and len(figures) >= 2:
            if keep_wrapped_captions:
                wraps, actions = _wrapped_caption_lines(layout, keep_paired_actions=keep_paired_actions)
                if wraps:
                    paired = _paired_captions(
                        lines, source, segments, figures, wraps, actions, keep_rowwise_captions=keep_rowwise_captions,
                    )
            if not paired:
                paired = _paired_captions(lines, source, segments, figures, {})
            if not paired and keep_dash_captions and keep_paired_dash_captions and len(figures) == 2:
                # Require a complete row. Partial matches must not authorize
                # recovery of compact images or consume unrelated instructions.
                candidates = _dash_caption_labels(source, layout, pair=True)
                if candidates:
                    paired = _paired_captions(lines, source, segments, figures, {}, dash_labels=candidates)
                    if paired:
                        dash_labels = candidates
        captions_by_key = {}
        instructions = {}
        try:
            if paired:
                captions_by_key, lines, rows, instructions = paired
                overlays = consumed = ()
            else:
                lines, rows, overlays, consumed = _figure_text_rows(lines, source, figures, native, match_labels=pins)
        except ValueError:
            # A bitmap can supply the connector housings while separate paths
            # and same-row text supply the wires and pins. Match these labels
            # by their exact source occurrences, preserving every prose row.
            if not (keep_marked_labels and marked and len(figures) == 1):
                return {}
            lines, rows, overlays, consumed = _figure_text_rows(lines, source, figures, native, match_labels=True)
            if not _distinct_pin_labels(overlays):
                return {}
            marked_labels = True
        if not lines and not paired:
            return {}

        slots = {}
        captions = set()
        # Use the verified row order even if picture tops differ by a fraction of a point.
        if paired:
            ordered = [(key, figures[key]) for key in captions_by_key]
        else:
            ordered = sorted(figures.items(), key=lambda item: (round(item[1][1], 2), item[1][0]))
        previous = None
        for key, box in ordered:
            left, top, right, bottom = box
            if previous and top < previous[3]:
                if abs(top - previous[1]) > 2 or left < previous[2]:
                    return {}
            previous = box
            gap = sum(bounds[3] <= top for _, bounds in lines)
            if any(bounds[1] < bottom for _, bounds in lines[gap:]):
                return {}
            if gap in (0, len(lines)) and (
                right - left < float(layout.attrib["width"]) / 4 or bottom - top < float(layout.attrib["height"]) / 8
            ):
                # Keep small recurring header/footer artwork on the legacy path.
                return {}
            caption_lines = captions_by_key.get(key, ())
            if keep_single_captions and keep_wrapped_captions and len(figures) == 1:
                caption_lines = _single_wrapped_caption(layout, lines, rows, segments, box, gap)
            for index in (gap - 1, gap):
                if not 0 <= index < len(lines) or rows[index] in caption_lines:
                    continue
                line, (x0, y0, x1, y1) = lines[index]
                distance = top - y1 if index < gap else y0 - bottom
                # A centered label can extend slightly past a narrow portrait diagram.
                height = y1 - y0
                center = (x0 + x1) / 2
                centered_dash = (line in dash_labels and segments[rows[index]].get("kind") == "text"
                                 and left - height <= x0 < x1 <= right + height and abs(center - (left + right) / 2) <= 2)
                if (0 <= distance <= 2 * height and left <= center <= right
                        and (centered_dash or _PRINTED_CAPTION.fullmatch(line))
                        and line == segments[rows[index]].get("text")):
                    if caption_lines or index in captions:
                        return {}
                    caption_lines = (rows[index],)
                    captions.add(index)
            if (native or marked_labels) and not caption_lines:
                return {}
            crop = None
            if overlays or native:
                crop = _render_labelled_crop(payload, page_number, box)
                if not crop or ((native or marked_labels) and not _complete_drawing_crop(crop, box, overlays)):
                    return {}
            elif key in marked:
                # Failure here still leaves a useful embedded original,
                # with the same measured position and caption.
                try:
                    crop = _render_labelled_crop(payload, page_number, box)
                except (OSError, subprocess.SubprocessError):
                    crop = None
            insertion = rows[-1] + 1 if rows else 0
            if gap < len(rows):
                insertion = rows[gap]
            slots[key] = _FigureSlot(insertion, caption_lines, consumed, crop, marked_labels, bool(paired),
                                     dash_caption=any(source[i] in dash_labels for i in caption_lines),
                                     instruction=instructions.get(key))
        return slots
    except Exception:
        # Geometry is optional. Preserve the unmodified figure and text if
        # either reader cannot prove the same placement.
        return {}


def clipped_figure_text_gap(page, text, segments, image_key, *, step_parser=None):
    """Place a direct image in a proven native-text gap inside a full rectangular clip."""
    from .article_document import segment_plain_article_text

    paragraphs = [[], []]
    font_bounds = [[], []]
    phase = 0
    clip = figure = None

    def visit_operand(operator, operands, matrix, _text_matrix):
        nonlocal phase, clip, figure
        if operator in (b"W", b"W*") and not phase:
            if tuple(matrix) != (1, 0, 0, 1, 0, 0):
                raise ValueError("transformed PDF clip")
            x, y, width, height = map(float, operations[draw - 5][0])
            clip = _rectangle((x, y, x + width, y + height))
        if operator == b"Do":
            if list(operands) != [image_key] or not _upright_matrix(matrix):
                raise ValueError("ambiguous PDF figure transform")
            width, _, _, height, x, y = matrix
            figure = _rectangle((x, y, x + width, y + height))
            phase = 1

    def visit_text(value, matrix, text_matrix, font, size):
        paragraphs[phase].append(value)
        stripped = value.strip()
        if not stripped:
            return
        if (len(stripped.splitlines()) != 1 or not _upright_matrix(matrix)
                or not _upright_matrix(text_matrix) or font is None or font.get("/Subtype") != "/Type1"):
            raise ValueError("ambiguous PDF text geometry")
        bbox = font["/FontDescriptor"]["/FontBBox"]
        baseline = matrix[3] * text_matrix[5] + matrix[5]
        scale = matrix[3] * text_matrix[3] * float(size) / 1000
        bottom, top = (float(bbox[index]) * scale + baseline for index in (1, 3))
        if scale <= 0 or not math.isfinite(bottom) or not math.isfinite(top) or bottom >= top:
            raise ValueError("invalid PDF font bounds")
        font_bounds[phase].append((bottom, top))

    try:
        if page.rotation != 0 or page.get("/Group") or not isinstance(image_key, str):
            return None
        image = page["/Resources"]["/XObject"][image_key]
        if image.get("/Subtype") != "/Image" or any(key in image for key in ("/Mask", "/SMask", "/ImageMask", "/OC")):
            return None
        operations = page.get_contents().operations
        operators = [operator for _, operator in operations]
        if operators.count(b"Do") != 1:
            return None
        draw = operators.index(b"Do")
        preface, following = operators[:draw - 6], operators[draw + 3:]
        clip_scope = operators[draw - 6:draw]
        last_path = next((op for op in reversed(preface) if op in _PATH_BUILDERS | _PATH_PAINTS | {b"n"}), None)
        if (len(clip_scope) != 6 or clip_scope[2] not in (b"W", b"W*")
                or clip_scope != [b"q", b"re", clip_scope[2], b"n", b"q", b"cm"]
                or operators[draw + 1:draw + 3] != [b"Q", b"Q"]
                or preface.count(b"q") != preface.count(b"Q") or last_path in _PATH_BUILDERS
                or set(preface) & {b"W", b"W*"}
                or set(operators) & (_AMBIGUOUS_OPERATORS - {b"W", b"W*"})
                or set(following) & (_PATH_PAINTS | {b"sh"})):
            return None

        source = normalized_native_pdf_text(page.extract_text(visitor_operand_before=visit_operand, visitor_text=visit_text))
        before, after = (normalized_native_pdf_text("".join(part)) for part in paragraphs)
        if (source != text or source != before + "\n" + after or not before or not after
                or clip is None or figure is None or not all(font_bounds)):
            return None
        left, bottom, right, top = figure
        if (min(right - left, top - bottom) < 64
                or min(lower for lower, _ in font_bounds[0]) <= top
                or max(upper for _, upper in font_bounds[1]) >= bottom):
            return None
        # Permit rounding in a producer's rectangle coordinates only. Reject
        # any meaningful crop or a link annotation painted over the image.
        if (not _contains_figure(clip, figure, rounding=0.001)
                or not all(_contains_figure(_rectangle(box), figure) for box in (page.cropbox, page.mediabox))
                or not _links_clear_of_figure(page, figure)):
            return None

        leading = segment_plain_article_text(before, step_parser=step_parser)
        trailing = segment_plain_article_text(after, step_parser=step_parser)
        if leading and trailing and leading + trailing == segments:
            return len(leading)
    except Exception:
        # Geometry is optional. A PDF reader failure leaves the standard projection usable.
        return None
    return None


def figure_text_gaps(
    page, text, segments, page_image_keys, *, allow_margin_images=False, allow_single_line_figure=False,
):
    """Find insertion slots in visual order without changing the native text."""
    lines = text.splitlines()
    single_line = len(lines) == 1
    if (not lines or single_line and not allow_single_line_figure
            or lines != [block.get("text") for block in segments]
            or not page_image_keys or any(not isinstance(key, str) for key in page_image_keys)):
        return {}

    extracted_keys = set(page_image_keys)
    bounds = {}
    text_boxes = []

    def visit_operand(operator, operands, matrix, _text_matrix):
        if operator in _AMBIGUOUS_OPERATORS:
            raise ValueError("ambiguous painted content")
        if operator == b"Do":
            if len(operands) != 1 or operands[0] not in extracted_keys or not _upright_matrix(matrix):
                raise ValueError("ambiguous figure placement")
            image_key = operands[0]
            if image_key in bounds:
                raise ValueError("figure drawn more than once")
            width, _, _, height, x, y = matrix
            bounds[image_key] = (x, y, x + width, y + height)

    def visit_text(value, matrix, text_matrix, _font, font_size):
        line = re.sub(r"[ \t]+", " ", value).strip()
        if not line:
            return
        if (
            len(text_boxes) >= len(lines) or line != lines[len(text_boxes)]
            or not _upright_matrix(matrix) or not _upright_matrix(text_matrix)
        ):
            raise ValueError("ambiguous native text positions")
        x = text_matrix[4] * matrix[0] + matrix[4]
        y = text_matrix[5] * matrix[3] + matrix[5]
        height = font_size * text_matrix[3] * matrix[3]
        if not all(map(math.isfinite, (x, y, height))) or height <= 0:
            raise ValueError("invalid native text positions")
        # A full em above and below the baseline keeps near misses in the fallback.
        text_boxes.append((x, y, height))

    try:
        if page.rotation != 0 or page.get("/Annots"):
            return {}
        for image_key in page_image_keys:
            if image_key in (getattr(page, "inline_images", None) or ()):
                continue
            image = page["/Resources"]["/XObject"][image_key]
            if image.get("/Subtype") != "/Image" or any(key in image for key in ("/Mask", "/SMask", "/OC")):
                return {}
        crop_left, crop_bottom, crop_right, crop_top = map(float, page.cropbox)
        _visit_figure_operators(page, visit_operand, visitor_text=visit_text)
    except Exception:
        # This optional layout pass must never replace usable text or images.
        return {}

    if bounds.keys() != extracted_keys or len(text_boxes) != len(lines):
        return {}
    column_left = text_boxes[0][0]
    if any(
        not (abs(x - column_left) <= 2 and crop_left <= x and crop_bottom <= y - height and y + height <= crop_top)
        for x, y, height in text_boxes
    ):
        return {}
    if any(first[1] <= second[1] for first, second in zip(text_boxes, text_boxes[1:])):
        # Drawing order is not reading order. Keep the original text order.
        return {}
    ordered = sorted(bounds.items(), key=lambda item: item[1][3], reverse=True)
    if any(upper[1][1] <= lower[1][3] for upper, lower in zip(ordered, ordered[1:])):
        return {}
    if single_line:
        if len(ordered) != 1:
            return {}
        key, (left, bottom, right, top) = ordered[0]
        x, y, height = text_boxes[0]
        margin = (crop_top - crop_bottom) / 10
        # This narrow case admits a full-size diagram immediately below its
        # line in the page body. Header and footer art stays outside the path.
        if (abs(left - x) <= 2 and crop_left <= left < right <= crop_right
                and right - left >= 64 and top - bottom >= 64
                and crop_bottom + margin <= bottom and y + height <= crop_top - margin
                and 0 < y - height - top <= top - bottom):
            return {key: 1}
        return {}
    if allow_margin_images:
        text_top = max(y + height for _, y, height in text_boxes)
        text_bottom = min(y - height for _, y, height in text_boxes)
    gaps = {}
    for key, (left, bottom, right, top) in ordered:
        if not (crop_left <= left < right <= crop_right and crop_bottom <= bottom < top <= crop_top):
            return {}
        if allow_margin_images and (bottom > text_top or top < text_bottom):
            continue
        if any(not left - 2 <= x < right for x, _, _ in text_boxes):
            return {}
        gap = next((i for i, (_, y, height) in enumerate(text_boxes) if y - height <= top), len(text_boxes))
        if not 0 < gap < len(text_boxes) or any(y + height >= bottom for _, y, height in text_boxes[gap:]):
            return {}
        gaps[key] = gap
    return gaps
