"""Bind Banktwo GUID anchors to the exact immutable article slots."""

from collections import Counter
from hashlib import sha256
import json
import re
from urllib.parse import parse_qs, urlsplit

from .bankone_first_draft_structure import _Markup, _compact, _descendants
from .retained_inline_article_links import _exact_label, _slots
from .source_connector_client import _valid_article_link_bindings


_GUID_PATH = re.compile(r"/api/v1/content/carids/[0-9]{1,20}/guid/[A-Za-z0-9_-]{1,160}")
_INLINE_TAGS = frozenset({"b", "em", "font", "i", "small", "span", "strong", "sub", "sup", "u"})
_MAX_LINKS = 128


class _BanktwoMarkup(_Markup):
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        element = self.elements[-1]
        if tag == "a" and ("class", "image") in attrs:
            element.hidden = True
        if tag != "a" or element.hidden:
            return
        refs = [value for name, value in attrs if name == "href"]
        if len(refs) != 1 or not refs[0]:
            return
        path = refs[0]
        if path.startswith('\\"') and path.endswith('\\"'):
            path = path[2:-2]
        if _GUID_PATH.fullmatch(path):
            element.reference = path

    def handle_data(self, data):
        if not self._stack[-1].hidden:
            super().handle_data(data)

    def anchors(self, span):
        for element in _descendants(span):
            if element.hidden or element.tag != "a" or not element.reference:
                continue
            parent = element.parent
            while parent is not span and parent.tag in _INLINE_TAGS:
                parent = parent.parent
            if parent is span:
                yield element


def _digest(value):
    return sha256(value.encode()).hexdigest()


def banktwo_article_markup(raw, media_type):
    """Read the markup covered by the Banktwo connector's authored lookup."""
    if media_type not in {"application/json", "application/hal+json"}:
        raise ValueError("BANKTWO_AUTHORED_ARTICLE_BODY_INVALID")
    value = json.loads(raw)
    embedded = value.get("_embedded") if isinstance(value, dict) else None
    data = embedded.get("data") if isinstance(embedded, dict) else None
    if not isinstance(data, dict):
        raise ValueError("BANKTWO_AUTHORED_ARTICLE_BODY_INVALID")
    article = data.get("article")
    if isinstance(article, dict):
        structured = any(isinstance(article.get(key), list) and article[key] for key in ("blocks", "steps"))
        for name in ("content",) if structured else ("body", "text", "content", "html"):
            markup = article.get(name)
            if isinstance(markup, str) and markup.strip():
                return markup
    elif article is None and "partsAndLabor" not in data:
        markup = data.get("content")
        if isinstance(markup, str) and markup.strip():
            return markup
    raise ValueError("BANKTWO_AUTHORED_ARTICLE_BODY_INVALID")


def banktwo_authored_guid_paths(html):
    """Return distinct visible same-document GUID paths in supplier order."""
    paths = dict.fromkeys(element.reference for element in _BanktwoMarkup(html).elements
                          if element.tag == "a" and element.reference)
    if len(paths) > _MAX_LINKS:
        raise ValueError("INLINE_ARTICLE_LINK_LIMIT")
    return list(paths)


_RESOURCE_PATH = re.compile(r"/v1/content/carids/([0-9]{1,20})/resource")
_CATALOG_PATH = re.compile(
    r"/api/v1/content/carids/([0-9]{1,20})/(?:articles/[0-9]{1,20}|components/(?:[A-Za-z0-9_-]{1,160}/){1,8}[A-Za-z0-9_-]{1,160})"
)
_DIAGRAM_FIGURE = re.compile(r"Figure ([1-9][0-9]{0,3}):\s*(\S.*)", re.I)
_DOCUMENT_ID = re.compile(r"Document ID:\s*[0-9]{1,20}", re.I)
MAX_DIAGRAM_CHILDREN = 4


def _catalog_car_id(locator):
    """Only catalog roots can expand. A GUID child can never become a root."""
    parsed = urlsplit(locator)
    if parsed.fragment:
        return None
    wrapper = _RESOURCE_PATH.fullmatch(parsed.path)
    if wrapper:
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
        if set(query) - {"path", "sourceQuery"} or len(query.get("path", [])) != 1:
            return None
        # Banktwo wraps the upstream localization separately from the resource
        # path. Accept only the same bounded fields as the resource connector.
        if "sourceQuery" in query:
            filters = query["sourceQuery"]
            if len(filters) != 1 or not 1 <= len(filters[0]) <= 128:
                return None
            fields = parse_qs(filters[0], keep_blank_values=True, strict_parsing=True)
            if not fields or set(fields) - {"locale", "region"} or any(
                len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", values[0])
                for values in fields.values()
            ):
                return None
        path = query["path"][0]
    elif not parsed.query:
        path = parsed.path
    else:
        return None
    match = _CATALOG_PATH.fullmatch(path)
    if match and (not wrapper or wrapper[1] == match[1]):
        return match[1]
    return None


def diagram_index_paths(resource, document, descriptor):
    """Prove a one-to-one map from visible figure paragraphs to same-car GUIDs."""
    if (descriptor.get("category") != "Diagrams" or resource.media_type != "application/hal+json"
            or resource.metadata.get("source_provider") != "banktwo" or resource.metadata.get("kind") != "article"):
        return ()
    blocks = document["blocks"]
    if not blocks or any(block["type"] != "paragraph" or block.get("images") for block in blocks):
        return ()
    labels = [block["text"] for block in blocks]
    if _DOCUMENT_ID.fullmatch(labels[0]):
        labels = labels[1:]
    if not 1 <= len(labels) <= MAX_DIAGRAM_CHILDREN:
        return ()
    try:
        car_id = _catalog_car_id(resource.source_uri)
        payload = json.loads(resource.payload)
        article = payload["_embedded"]["data"]["article"]
        if (not car_id or str(payload["car"]["id"]) != car_id or not isinstance(article, dict)
                or article.get("steps") or article.get("blocks")):
            return ()
        markup = _BanktwoMarkup(banktwo_article_markup(resource.payload, resource.media_type))
    except (KeyError, TypeError, ValueError):
        return ()

    anchors = [node for node in markup.elements if node.tag == "a" and not node.hidden]
    if len(anchors) != len(labels):
        return ()
    numbers = set()
    paths = []
    for anchor, text in zip(anchors, labels, strict=True):
        span = anchor.parent
        while span.tag in _INLINE_TAGS:
            span = span.parent
        match = _DIAGRAM_FIGURE.fullmatch(text)
        label = markup.label(anchor)
        if (not match or match[1] in numbers or not anchor.reference
                or not anchor.reference.startswith(f"/api/v1/content/carids/{car_id}/guid/")
                or span.tag != "p" or markup.label(span) != text or label not in (text, match[2])
                or not _exact_label(text, label) or len(label.encode()) > 384):
            return ()
        numbers.add(match[1])
        paths.append(_digest(anchor.reference))
    return tuple(paths) if len(set(paths)) == len(paths) else ()


def preserve_guid_index(resource, document, title):
    """Keep exact labels when the entire bound GUID document is a link index."""
    blocks = document["blocks"]
    if not blocks or len(blocks) > _MAX_LINKS + 1:
        return False
    title_block = blocks[0] if blocks[0]["type"] == "paragraph" and blocks[0]["text"] == title else None
    choices = [block for block in blocks if block is not title_block and block["type"] != "heading"]
    if not choices or any(block["type"] != "paragraph" for block in choices):
        return False
    locator = urlsplit(resource.source_uri)
    query = parse_qs(locator.query, keep_blank_values=True)
    path = locator.path
    if query:
        if set(query) != {"path"} or len(query["path"]) != 1:
            return False
        path = query["path"][0]
    if locator.fragment or not _GUID_PATH.fullmatch(path):
        return False
    vehicle_prefix, _, _ = path.rpartition("/guid/")
    try:
        markup = _BanktwoMarkup(banktwo_article_markup(resource.payload, resource.media_type))
    except ValueError:
        return False
    authored = []
    for element in markup.elements:
        if element.hidden or element.tag != "p":
            continue
        anchors = tuple(markup.anchors(element))
        if len(anchors) == 1:
            anchor = anchors[0]
            label = markup.label(anchor)
            if label == markup.label(element) and anchor.reference != path and anchor.reference.startswith(vehicle_prefix + "/guid/"):
                authored.append((label, anchor.reference))
    if (len(authored) != len(choices)
            or [_compact(block["text"]) for block in choices] != [label for label, _ in authored]
            or len({label for label, _ in authored}) != len(choices)
            or len({target for _, target in authored}) != len(choices)):
        return False
    if title_block:
        title_block.update(type="heading", level=2)
    for choice in choices:
        choice["type"] = "link"
    return True


def _banktwo_slots(document):
    slots = _slots(document)
    for block in document.get("blocks", ()):
        if block["type"] == "link" and not block.get("href") and not block.get("target_ref_sha256"):
            slots[block["block_id"], -1] = ("p", block["text"], None)
    return slots


def _unique_table_cells(document, texts):
    """Index a data cell only when its complete text identifies one plain slot."""
    slots = {}
    blocks = document["blocks"]
    block_counts = Counter(block.get("block_id") for block in blocks)
    for block in blocks:
        if block["type"] != "table":
            continue
        block_id = block.get("block_id")
        for row_index, row in enumerate(block["rows"]):
            cells = row["cells"] if isinstance(row, dict) else row
            for column, cell in enumerate(cells):
                text = cell.get("text") if isinstance(cell, dict) else cell
                if not isinstance(text, str) or text not in texts:
                    continue
                if (text in slots or not block_id or block_counts[block_id] != 1
                        or isinstance(cell, dict) and any(cell.get(key) for key in (
                            "table_header", "blocks", "images", "article_links",
                        ))):
                    slots[text] = None
                else:
                    slots[text] = (block_id, row_index, column)
    return slots


def _circuit_anchors(markup, span, text):
    """Reject the entire cell if an anchor is nested, partial, or ambiguous."""
    labels = [part.strip() for part in text.split(",")]
    if (span.parent.tag != "tr" or span.parent.parent.tag not in {"table", "tbody"}
            or len(set(labels)) != len(labels)):
        return []
    anchors = {}
    for child in span.children:
        label = markup.label(child)
        # Check the authored boundary itself, since one circuit number may
        # also be a prefix of a different number in this cell.
        if (child.hidden or child.children or not label.isdecimal() or len(label) > 384
                or child.start > span.start and markup.text[child.start - 1].isdigit()
                or child.end < span.end and markup.text[child.end].isdigit()):
            return []
        # Some rows wrap an unlinked circuit number in a plain span.
        if child.tag == "span" and not child.reference:
            continue
        if child.tag != "a" or not child.reference or child.reference in anchors:
            return []
        anchors[child.reference] = label
    return [(label, _digest(path)) for path, label in anchors.items()]


def _circuit_table_links(markup, targets, source_document, canonical_document):
    spans = {}
    for span in markup.elements:
        if span.tag != "td" or span.hidden:
            continue
        text = markup.label(span)
        if re.fullmatch(r"[0-9]+(?: *, *[0-9]+)+", text):
            spans[text] = None if text in spans else span
    if not spans:
        return []

    source = _unique_table_cells(source_document, spans)
    reader = _unique_table_cells(canonical_document, spans)
    links = []
    for text, span in spans.items():
        slot = source.get(text)
        if span is None or not slot or reader.get(text) != slot:
            continue
        block, row, column = slot
        cell_hash = _digest(text)
        for label, authored in _circuit_anchors(markup, span, text):
            if authored in targets:
                links.append({
                    "block_id": block, "table_row": row, "item_index": column, "cell_sha256": cell_hash,
                    "label": label, "label_sha256": _digest(label), "authored_id_sha256": authored,
                    "target_ref_sha256": targets[authored],
                })
    return links


def banktwo_inline_article_links(html, connector_bindings, source_document, canonical_document):
    """Project only labels that occur at the same authored source and reader locations."""
    if not _valid_article_link_bindings(connector_bindings):
        return []
    targets = {item["source_id_sha256"]: item["target_ref_sha256"] for item in connector_bindings}
    source_slots = _banktwo_slots(source_document)
    reader_slots = _banktwo_slots(canonical_document)
    count_by_span = Counter((tag, _compact(text)) for tag, text, _ in source_slots.values())
    markup = _BanktwoMarkup(html)
    resolved_by_span = {}
    for span in markup.elements:
        if span.hidden or span.tag not in {"p", "li"}:
            continue
        text = markup.label(span)
        key = (span.tag, text)
        if key not in count_by_span:
            continue
        hits = []
        for anchor in markup.anchors(span):
            label, authored = markup.label(anchor), _digest(anchor.reference)
            if authored in targets and len(label.encode()) <= 384 and _exact_label(text, label):
                hits.append((label, authored, targets[authored]))
        resolved_by_span.setdefault(key, []).append(tuple(hits))

    links = _circuit_table_links(markup, targets, source_document, canonical_document)
    for (block, index), (tag, text, _) in source_slots.items():
        reader = reader_slots.get((block, index))
        if not reader or reader[0] != tag:
            continue
        key = (tag, _compact(text))
        matches = resolved_by_span.get(key, ())
        # Repeated identical text is safe only when each authored occurrence
        # has the same links and its source slot counterpart is present.
        if (not matches or len(matches) != count_by_span[key]
                or any(match != matches[0] for match in matches)):
            continue
        for label, authored, target in matches[0]:
            if _exact_label(text, label) and _exact_label(reader[1], label):
                links.append({
                    "block_id": block, "item_index": index, "label": label, "label_sha256": _digest(label),
                    "authored_id_sha256": authored, "target_ref_sha256": target,
                })
    if len(links) > _MAX_LINKS:
        raise ValueError("INLINE_ARTICLE_LINK_LIMIT")
    return sorted(links, key=lambda item: (item["block_id"], item["item_index"], item["label_sha256"]))
