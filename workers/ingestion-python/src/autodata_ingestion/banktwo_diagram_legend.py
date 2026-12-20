"""Recognize Banktwo circuit keys and numbered sheets without prose."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from .banktwo_authored_article_links import (
    _BanktwoMarkup, _GUID_PATH, _RESOURCE_PATH, banktwo_article_markup,
)


_LABEL = re.compile(r"\([A-Z0-9_/-]{1,32}\) [A-Z0-9][a-zA-Z0-9_/-]*(?: [A-Z0-9][a-zA-Z0-9_/-]*){0,5}")


class _LegendMarkup(_BanktwoMarkup):
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "img" and ("type", "image/svg+xml") in attrs and ("hashyperlinks", "true") in attrs:
            self.elements[-1].reference = dict(attrs).get("src")


def is_diagram_legend(resource, document, descriptor):
    """Keep codes verbatim only on an exact, standalone diagram with a bound key."""
    blocks = document["blocks"]
    if (resource.media_type != "application/hal+json" or not 4 <= len(blocks) <= 513
            or blocks[0].get("type") != "image" or blocks[0].get("status") != "available"
            or not blocks[0].get("storage_key") or blocks[0].get("media_type") != "image/png"):
        return False
    for block in blocks[1:]:
        if (block.get("type") != "paragraph" or block.get("images") or block.get("article_links")
                or not _LABEL.fullmatch(block.get("text", ""))):
            return False
    try:
        locator = urlsplit(resource.source_uri)
        wrapper = _RESOURCE_PATH.fullmatch(locator.path)
        query = parse_qs(locator.query, keep_blank_values=True)
        if not wrapper or locator.fragment or set(query) != {"path"} or len(query["path"]) != 1:
            return False
        path = query["path"][0]
        prefix = f"/api/v1/content/carids/{wrapper[1]}/"
        if not _GUID_PATH.fullmatch(path) or not path.startswith(prefix):
            return False
        data = json.loads(resource.payload)
        if data.get("title") != descriptor.get("title") or not descriptor.get("title"):
            return False
        markup = _LegendMarkup(banktwo_article_markup(resource.payload, resource.media_type))
    except (ValueError, TypeError, AttributeError):
        return False
    visible = [node for node in markup.elements if not node.hidden and node.tag not in
               {"html", "head", "meta", "body", "br"}]
    if len(visible) != len(blocks) or visible[0].tag != "img":
        return False
    image_path = (visible[0].reference or "").partition("?")[0]
    if not image_path.startswith(prefix) or not re.fullmatch(r"svgs/[A-Za-z0-9_-]{1,160}", image_path[len(prefix):]):
        return False
    return all(node.tag == "span" and markup.label(node) == block["text"]
               for node, block in zip(visible[1:], blocks[1:], strict=True))


def is_numbered_diagram(resource, document, descriptor, manifest, authored_images):
    """Require one placed, distinct SVG preview for every consecutive page."""
    if (descriptor.get("category") != "Diagrams" or resource.media_type != "application/hal+json"
            or resource.metadata.get("source_provider") != "banktwo" or resource.metadata.get("kind") != "article"):
        return False
    blocks = document["blocks"]
    count = len(authored_images)
    if (not count or len(blocks) != 1 + 2 * count or len(manifest) != len(blocks)
            or blocks[0].get("type") != "heading" or not descriptor.get("title")
            or blocks[0].get("text") != descriptor["title"]):
        return False
    if any(block.get("images") or block.get("article_links") or block.get("caption") for block in blocks):
        return False

    # Asset order can differ from placement order. Match by the captured PNG digest.
    previews = set()
    for original, preview in zip(manifest[1::2], manifest[2::2], strict=True):
        if (original["role"] != "asset_original" or original["media_type"] != "image/svg+xml"
                or preview["role"] != "asset" or preview["media_type"] != "image/png"
                or preview["opaque_ref"] != original["opaque_ref"]
                or preview.get("derived_from_sha256") != original["sha256"]):
            return False
        previews.add(preview["sha256"])
    if previews != authored_images:
        return False
    for number, (label, image) in enumerate(zip(blocks[1::2], blocks[2::2], strict=True), 1):
        if (label.get("type") != "paragraph" or label.get("text") != f"Page {number} of {count}"
                or image.get("type") != "image" or image.get("status") != "available"
                or image.get("media_type") != "image/png" or image.get("alt") != "Article illustration"
                or not image.get("asset_id") or not image.get("storage_key")
                or image.get("image_id") not in previews):
            return False
        previews.remove(image["image_id"])
    return True
