"""Identify Banktwo bulletins whose visible content is a sequence of scanned pages."""

from io import BytesIO
import json
import re

from .article_lifecycle_types import ResourceRef
from .bankone_first_draft_structure import _Markup, _compact


BULLETIN_PAGES_LAYOUT = "banktwo-bulletin-pages-v1"


class _BulletinMarkup(_Markup):
    def __init__(self, html):
        self.attributes = {}
        super().__init__(html)
        if len(self._stack) != 1:
            raise ValueError("Unclosed bulletin markup")

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        values = dict(attrs)
        if len(values) != len(attrs):
            raise ValueError("Duplicate bulletin attribute")
        self.attributes[self.elements[-1]] = values

    def handle_endtag(self, tag):
        if self._stack[-1].tag != tag:
            raise ValueError("Misnested bulletin markup")
        super().handle_endtag(tag)

    def page_source(self, page):
        style = self.attributes[page].get("style") or ""
        if (page.tag != "div" or len(page.children) != 1
                or not re.search(r"(?:^|;)\s*page-break-inside\s*:\s*avoid\s*(?:;|$)", style, re.I)):
            return None
        image = page.children[0]
        attrs = self.attributes[image]
        if image.tag != "img" or image.hidden or attrs.get("class") != "thumbnail":
            return None
        return attrs.get("src")


def bulletin_page_refs(resource, descriptor, blocks):
    """Match the exact hidden search layer before it can be split into repair steps."""
    if (descriptor.get("category") != "Technical Service Bulletins" or not descriptor.get("title")
            or resource.media_type != "application/hal+json" or resource.metadata.get("source_provider") != "banktwo"
            or resource.metadata.get("kind") != "article" or len(blocks) < 2 or blocks[-1].get("kind") != "text"):
        return ()
    try:
        article = json.loads(resource.payload)["_embedded"]["data"]["article"]
        if not isinstance(article, dict) or any(article.get(key) for key in ("blocks", "steps", "body", "text")):
            return ()
        markup = _BulletinMarkup(article["content"])
        [html] = markup._root.children
    except (KeyError, TypeError, ValueError):
        return ()
    if html.tag != "html" or [node.tag for node in html.children] not in (["head", "body"], ["body"]):
        return ()
    if len(html.children) == 2 and any(node.tag != "meta" for node in html.children[0].children):
        return ()
    body = html.children[-1]
    if body.hidden or len(body.children) != len(blocks):
        return ()
    *pages, layer = body.children
    if (layer.tag != "div" or not layer.hidden
            or not re.fullmatch(r"\s*display\s*:\s*none\s*;?\s*", markup.attributes[layer].get("style") or "", re.I)
            or any(link.tag != "a" or link.children for link in layer.children)):
        return ()
    text = markup.label(layer)
    if not text or text != _compact(markup.text) or text != blocks[-1].get("text"):
        return ()
    bindings = {item["source_url"]: item["resource_ref"] for item in resource.metadata.get("asset_bindings", [])}
    refs = []
    for page, block in zip(pages, blocks[:-1], strict=True):
        source = markup.page_source(page)
        ref = bindings.get(source)
        if (not ref or block.get("kind") != "image" or block.get("url") != source
                or block.get("asset_resource_ref") != ref):
            return ()
        refs.append(ref)
    return tuple(refs) if len(set(refs)) == len(refs) else ()


def verified_bulletin_pages(refs, localized, dimensions, cache):
    """Require a distinct, decodable, portrait letter-size JPEG for every placement."""
    if localized.keys() != set(refs) or len({item["sha256"] for item in localized.values()}) != len(refs):
        return False
    from PIL import Image

    for ref in refs:
        item = localized[ref]
        width, height = dimensions.get(item["object_key"], (0, 0))
        if (item["media_type"] != "image/jpeg" or width < 1000 or height < 1300
                or abs(width / height - 8.5 / 11) > 0.01):
            return False
        # Reading just the dimensions also succeeds on truncated scans.
        payload = cache[ResourceRef("banktwo", ref)].raw_resource
        try:
            with Image.open(BytesIO(payload), formats=["JPEG"]) as image:
                image.draft("L", (128, 128))
                image.load()
        except (Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError):
            return False
    return True
