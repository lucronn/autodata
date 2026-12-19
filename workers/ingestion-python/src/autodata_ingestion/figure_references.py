"""Bind Bank One's authored figure captions to the displayed image bytes."""

from collections import defaultdict
from hashlib import sha256
from html.parser import HTMLParser
import json
import re


_GRAPHIC_SOURCE = re.compile(r"/?api/source/MOTOR/graphic/([0-9]{1,20})")
_LABEL = re.compile(r"[0-9]{1,5}[A-Za-z]?|[A-Z]{2}[0-9]{2}[A-Z]{3}[0-9]{9}")
_CAPTION = re.compile(rf"(?:FIG\.?|FIGURE)\s+({_LABEL.pattern})\.?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_NONDISPLAY = {"script", "style", "template", "noscript", "textarea", "title", "svg", "iframe", "object"}


def bankone_graphic_locator(graphic_id: str) -> str:
    key = json.dumps({"kind": "graphic", "id": graphic_id}, separators=(",", ":"))
    return "bankone:asset:" + sha256(key.encode()).hexdigest()[:24]


class _Captions(HTMLParser):
    """Accept only an empty graphic immediately followed by its entire bold caption."""

    def __init__(self):
        super().__init__()
        self.pairs = set()
        self.hidden = []
        self._clear()

    def _clear(self):
        self.graphic = None
        self.open_tag = None
        self.label = None

    def handle_starttag(self, tag, attrs):
        hidden = tag in _NONDISPLAY or any(
            name == "hidden"
            or (name == "aria-hidden" and (value or "").strip().lower() == "true")
            or (name == "style" and _HIDDEN_STYLE.search(value or ""))
            for name, value in attrs
        )
        if self.hidden or hidden:
            if tag not in _VOID and (not self.hidden or tag == self.hidden[-1]):
                self.hidden.append(tag)
            self._clear()
            return
        if self.graphic and self.open_tag is None and tag in ("b", "strong"):
            self.open_tag = tag
            return
        self._clear()
        if tag in ("image", "img"):
            sources = [value for name, value in attrs if name == "src"]
            if len(sources) == 1 and (match := _GRAPHIC_SOURCE.fullmatch(sources[0] or "")):
                self.graphic = match[1]
                self.open_tag = "image" if tag == "image" else None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if not self.graphic or not data.strip():
            return
        if self.open_tag in ("b", "strong") and self.label is None:
            match = _CAPTION.fullmatch(data.strip().upper())
            if match:
                self.label = match[1]
                return
        self._clear()

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "image" and self.open_tag == tag:
            self.open_tag = None
            return
        if tag == self.open_tag and self.label:
            self.pairs.add((bankone_graphic_locator(self.graphic), self.label))
        self._clear()


def valid_figure_labels(labels):
    return isinstance(labels, dict) and all(
        isinstance(digest, str) and _DIGEST.fullmatch(digest)
        and isinstance(label, str) and _LABEL.fullmatch(label)
        for digest, label in labels.items()
    ) and len({value.upper() for value in labels.values()}) == len(labels)


def bankone_figure_labels(payload: bytes, provenance: list) -> dict[str, str]:
    """Return one-to-one label bindings, independent of media download order."""
    if b"api/source/MOTOR/graphic/" not in payload:
        return {}
    parser = _Captions()
    try:
        parser.feed(payload.decode("utf-8-sig"))
        parser.close()
    except (UnicodeDecodeError, ValueError, AssertionError):
        # Optional metadata must not invalidate an otherwise readable capture.
        return {}

    # Use the displayed asset, never the source SVG or an embedded attachment.
    by_locator = defaultdict(set)
    for record in provenance:
        if not isinstance(record, dict) or record.get("provider") != "bankone" or record.get("role") != "asset":
            continue
        locator, digest = record.get("locator"), record.get("sha256")
        if isinstance(locator, str) and isinstance(digest, str) and _DIGEST.fullmatch(digest.lower()):
            by_locator[locator].add(digest.lower())

    label_owners = defaultdict(set)
    captions = defaultdict(set)
    for locator, label in parser.pairs:
        label_owners[label].add(locator)
        digests = by_locator[locator]
        if len(digests) == 1:
            captions[next(iter(digests))].add(label)
    result = {}
    for digest, labels in captions.items():
        if len(labels) == 1:
            label, = labels
            if len(label_owners[label]) == 1:
                result[digest] = label
    return result
