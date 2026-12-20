"""Normalize provider procedure pages into the catalog consumer shape."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Mapping, Sequence

from .article_document import (
    build_ordered_document,
    document_from_steps,
    has_structured_list_items,
    segment_plain_article_text,
    validate_ordered_document,
)
from .article_lifecycle_types import (
    BANKONE_DEFINITION_HEADING_LAYOUT,
    BANKONE_LIST_BOUNDARY_LAYOUT,
    BANKONE_HTML_FLOW_LAYOUT,
    BANKTWO_GUID_INDEX_LAYOUT,
    BANKTWO_LIST_NOTICE_LAYOUT,
    HTML_BOUND_IMAGE_LAYOUT,
    HTML_DOCUMENT_LINK_LAYOUT,
    HTML_INLINE_ARTICLE_LINK_LAYOUT,
    HTML_MEDIA_TABLE_HEADER_LAYOUT,
    HTML_TABLE_CELL_HEADER_LAYOUT,
    HTML_TABLE_LIST_LAYOUT,
    HTML_NESTED_TABLE_LAYOUT,
    HTML_NUMERIC_SUPERSCRIPT_LAYOUT,
    HTML_SECTION_TITLE_LAYOUT,
    HTML_TABLE_CAPTION_LAYOUT,
    HTML_TABLE_SPAN_LAYOUT,
    LEADING_DECIMAL_LAYOUT,
    MIXED_HTML_PDF_LAYOUT,
    PDF_READING_LAYOUT,
    STRUCTURED_TABLE_COLUMNS_LAYOUT,
)
from .pdf_figure_order import PDF_DOCUMENT_DATE_LAYOUT, PDF_DOCUMENT_HEADER_LAYOUT
from .pdf_tables import PDF_TABLE_LAYOUT


_COMPONENT_TERMS = {
    "oil_pump": "oil pump",
    "water_pump": "water pump",
    "timing_belt": "timing belt",
    "power_steering_pump": "power steering pump",
    "alternator": "alternator",
    "starter": "starter",
    "brakes": "brake",
    "brake_pads": "brake pad",
    "brake_rotor": "brake rotor",
    "brake_caliper": "brake caliper",
}

CONTENT_STATUS_LIST_ONLY = "list_only"
CONTENT_STATUS_COMPLETE = "content_complete"


def normalize_captured_document(captured):
    """Rebuild the worker input from the retained observation and its media manifest."""
    context = captured["captured_context"]
    return normalize_procedure_article({
        "article_id": str(captured["canonical_article_id"]),
        "title": context["descriptor"].get("title"),
        "normalized_document": captured["source_document"],
        "blocks": captured["source_document"]["blocks"],
        "images": captured["source_images"],
        "body": captured["source_body"],
        "steps": captured["source_steps"],
        "evidence_ids": context["evidence_ids"],
    }, resource_manifest=captured["resource_manifest"])["normalized_document"]


def normalize_procedure_article(
    article: Mapping[str, Any], *, resource_manifest: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Return one source-agnostic procedure article for catalog persistence.

    Provider HTML/blocks are converted into ordered consumer steps once. The
    returned record is safe to store in ``catalog_articles.steps`` and to serve
    directly to compose/display without title guessing.
    """

    out = deepcopy(dict(article))
    _ensure_classification(out)
    # A captured ordered document is authoritative. Normalization must not
    # abbreviate its tables, interleaved media or nested content via old steps.
    authoritative_source = any(
        entry.get("role") in {"body", "document_asset"} and entry.get("pdf_reading_layout") == PDF_READING_LAYOUT
        or entry.get("role") == "body" and (
            entry.get("html_table_caption_layout") == HTML_TABLE_CAPTION_LAYOUT
            or entry.get("html_media_table_header_layout") == HTML_MEDIA_TABLE_HEADER_LAYOUT
            or entry.get("html_table_cell_header_layout") == HTML_TABLE_CELL_HEADER_LAYOUT
            or entry.get("html_table_list_layout") == HTML_TABLE_LIST_LAYOUT
            or entry.get("html_nested_table_layout") == HTML_NESTED_TABLE_LAYOUT
            or entry.get("html_numeric_superscript_layout") == HTML_NUMERIC_SUPERSCRIPT_LAYOUT
            or entry.get("html_document_link_layout") == HTML_DOCUMENT_LINK_LAYOUT
            or entry.get("html_inline_article_link_layout") == HTML_INLINE_ARTICLE_LINK_LAYOUT
            or entry.get("html_section_title_layout") == HTML_SECTION_TITLE_LAYOUT
            or entry.get("bankone_html_flow_layout") == BANKONE_HTML_FLOW_LAYOUT
            or entry.get("bankone_definition_heading_layout") == BANKONE_DEFINITION_HEADING_LAYOUT
            or entry.get("bankone_list_boundary_layout") == BANKONE_LIST_BOUNDARY_LAYOUT
            or entry.get("banktwo_list_notice_layout") == BANKTWO_LIST_NOTICE_LAYOUT
            or entry.get("banktwo_guid_index_layout") == BANKTWO_GUID_INDEX_LAYOUT
            or entry.get("html_bound_image_layout") == HTML_BOUND_IMAGE_LAYOUT
            or entry.get("mixed_html_pdf_layout") == MIXED_HTML_PDF_LAYOUT
            or entry.get("html_table_span_layout") == HTML_TABLE_SPAN_LAYOUT
            or entry.get("leading_decimal_layout") == LEADING_DECIMAL_LAYOUT
            or entry.get("structured_table_columns_layout") == STRUCTURED_TABLE_COLUMNS_LAYOUT
        ) or entry.get("role") == "document_asset" and (
            entry.get("pdf_table_layout") == PDF_TABLE_LAYOUT
            or entry.get("pdf_document_date_layout") == PDF_DOCUMENT_DATE_LAYOUT
            or entry.get("pdf_document_header_layout") == PDF_DOCUMENT_HEADER_LAYOUT
        )
        for entry in resource_manifest
    )
    if isinstance(out.get("normalized_document"), Mapping) and (authoritative_source or not _undersegmented_article(out)):
        from .article_document import project_ordered_document
        out.update(project_ordered_document(out["normalized_document"]))
        out.pop("blocks", None)
        out["content_status"] = _content_status_for(out)
        return out
    if _steps_are_consumer_shaped(out.get("steps")):
        body = str(out.get("body") or "").strip()
        if _undersegmented_article(out) and body:
            blocks = segment_plain_article_text(body)
            out["normalized_document"] = build_ordered_document(out, blocks)
            out["steps"] = build_consumer_steps(out, blocks)
        elif not isinstance(out.get("normalized_document"), Mapping):
            out["normalized_document"] = document_from_steps(out)
        out.pop("blocks", None)
        out["content_status"] = _content_status_for(out)
        return out

    blocks = out.get("blocks")
    if not isinstance(blocks, list):
        steps_field = out.get("steps")
        if _steps_are_provider_blocks(steps_field):
            blocks = steps_field
        elif isinstance(steps_field, list) and steps_field and _steps_are_consumer_shaped(steps_field):
            out["steps"] = list(steps_field)
            if _undersegmented_article(out):
                body = str(out.get("body") or "").strip()
                rebuild_blocks = segment_plain_article_text(body) if body else None
                if rebuild_blocks:
                    out["normalized_document"] = build_ordered_document(out, rebuild_blocks)
                    out["steps"] = build_consumer_steps(out, rebuild_blocks)
            elif not isinstance(out.get("normalized_document"), Mapping):
                out["normalized_document"] = document_from_steps(out)
            out.pop("blocks", None)
            out["content_status"] = _content_status_for(out)
            return out
        elif isinstance(steps_field, list) and all(isinstance(step, str) for step in steps_field):
            blocks = [{"kind": "text", "text": f"{index}. {step}"} for index, step in enumerate(steps_field, 1)]
        else:
            body = str(out.get("body") or "").strip()
            blocks = segment_plain_article_text(body) if body else []
    elif blocks and all(isinstance(step, str) for step in blocks):
        # AutoAPI detail pages expose ordered <li> items as strings. Keep each
        # item as an independent block so normalization preserves source order.
        blocks = [{"kind": "text", "text": f"{index}. {step}"} for index, step in enumerate(blocks, 1)]

    out["normalized_document"] = build_ordered_document(out, blocks)
    out["steps"] = build_consumer_steps(out, blocks)
    out.pop("blocks", None)
    if not str(out.get("body") or "").strip() and out["steps"]:
        out["body"] = _body_from_steps(out["steps"])
    out["content_status"] = _content_status_for(out)
    return out


def build_consumer_steps(
    article: Mapping[str, Any],
    blocks: Any,
) -> list[dict[str, Any]]:
    """Convert interleaved provider blocks into ordered consumer steps."""

    component = str(article.get("component") or "service")
    kind = str(article.get("procedure_kind") or "procedure")
    article_title = _text(article.get("title"))
    heading_keys = {
        re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
        for value in (
            article_title,
            article_title.split(">>", 1)[0],
            component.replace("_", " "),
            _COMPONENT_TERMS.get(component, ""),
        )
        if value
    }
    if not isinstance(blocks, list):
        blocks = [{"kind": "text", "text": article.get("body", "")}]
    pending_images: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    current_phase = "removal" if kind == "removal_and_installation" else kind
    section_start = True
    # Body-only sources and provider blocks may contain several numbered lines.
    # Split before whitespace normalization erases their boundaries.
    expanded_blocks = []
    for block in blocks:
        if isinstance(block, Mapping) and block.get("kind") in {"ordered_list", "unordered_list", "list"}:
            start = block.get("start") if block.get("kind") == "ordered_list" else None
            try:
                start = max(1, int(start)) if start is not None else 1
            except (TypeError, ValueError):
                start = 1
            for offset, item in enumerate(block.get("items") or block.get("values") or []):
                text = item.get("text") if isinstance(item, Mapping) else item
                text = str(text or "").strip()
                if text:
                    prefix = f"{start + offset}. " if block.get("kind") == "ordered_list" else ""
                    expanded_blocks.append({**block, "kind": "text", "text": f"{prefix}{text}"})
        elif isinstance(block, Mapping) and block.get("kind") != "image":
            lines = str(block.get("text") or "").splitlines()
            expanded_blocks.extend({**block, "text": line} for line in lines)
        else:
            expanded_blocks.append(block)
    for block in expanded_blocks:
        if not isinstance(block, Mapping):
            continue
        if block.get("kind") == "image":
            image = {
                key: block[key]
                for key in ("url", "alt", "image_id", "evidence_ids", "storage_key", "source_article_ids")
                if block.get(key)
            }
            if article.get("article_id"):
                image["source_article_ids"] = [str(article["article_id"])]
            if image.get("url") or image.get("storage_key"):
                pending_images.append(image)
            continue
        text = _text(block.get("text"))
        if not text:
            continue
        heading_key = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
        if heading_key in {"removal", "removals", "removal procedure", "removal procedures"}:
            current_phase = "removal"
            section_start = True
            continue
        if heading_key in {
            "installation",
            "installations",
            "installation procedure",
            "installation procedures",
        }:
            current_phase = "installation"
            section_start = True
            continue
        if heading_key in heading_keys:
            continue
        evidence_ids = [
            str(value)
            for value in block.get("evidence_ids", article.get("evidence_ids", []))
            if str(value).strip()
        ]
        starts_step = bool(re.match(r"^\d+[.)]\s", text)) or not steps or section_start
        if starts_step:
            # Headings alone set phase. Do not flip phase from verbs such as
            # "Remove residual gasket" inside an INSTALLATION section — that
            # mis-tags steps and later compose sorts would shuffle them.
            steps.append(
                {
                    "action": _step_action(text, component, kind),
                    "instructions": [],
                    "components": [component],
                    "source_article_ids": [str(article.get("article_id"))],
                    "evidence_ids": sorted(set(evidence_ids)),
                    "images": pending_images,
                    "phase": current_phase,
                }
            )
            pending_images = []
            section_start = False
        else:
            current = steps[-1]
            current["instructions"].append(text)
            current["evidence_ids"] = sorted(
                set(current.get("evidence_ids", [])) | set(evidence_ids)
            )
    if pending_images and steps:
        steps[-1]["images"].extend(pending_images)
    return steps


def article_is_content_complete(article: Mapping[str, Any]) -> bool:
    """True when the article may be served from catalog without re-fetch."""

    status = str(article.get("content_status") or "").casefold()
    if status == CONTENT_STATUS_COMPLETE:
        return True
    if status == CONTENT_STATUS_LIST_ONLY:
        return False
    steps = article.get("steps")
    if _steps_are_consumer_shaped(steps) and steps:
        return True
    body = str(article.get("body") or "").strip()
    return len(body) >= 80


def _ensure_classification(article: dict[str, Any]) -> None:
    title = str(article.get("title") or "")
    title_key = title.casefold()
    if not str(article.get("component") or "").strip():
        for component, term in _COMPONENT_TERMS.items():
            if term in title_key or component.replace("_", " ") in title_key:
                article["component"] = component
                break
    if not str(article.get("procedure_kind") or "").strip():
        if "removal and installation" in title_key:
            article["procedure_kind"] = "removal_and_installation"
        elif "removal" in title_key:
            article["procedure_kind"] = "removal"
        elif "installation" in title_key:
            article["procedure_kind"] = "installation"
    article_id = str(article.get("article_id") or "")
    if not str(article.get("provider") or "").strip() and (
        article_id.startswith("merged:autoapitwo")
        or article_id.startswith("autoapitwo:")
    ):
        article["provider"] = "autoapitwo"
    if not str(article.get("content_kind") or "").strip():
        article["content_kind"] = "procedure"


def _content_status_for(article: Mapping[str, Any]) -> str:
    document = article.get("normalized_document")
    if isinstance(document, Mapping):
        errors = validate_ordered_document(document)
        blocks = document.get("blocks")
        if errors or not isinstance(blocks, list):
            return CONTENT_STATUS_LIST_ONLY
        readable = any(
            isinstance(block, Mapping)
            and (
                str(block.get("text") or "").strip()
                or str(block.get("type") or "") in {"image", "table", "ordered_list", "unordered_list"}
            )
            for block in blocks
        )
        structural_content = any(
            isinstance(block, Mapping)
            and str(block.get("type") or "") in {"step", "table", "image", "ordered_list", "unordered_list", "callout"}
            for block in blocks
        )
        if readable and (structural_content or len(str(article.get("body") or "").strip()) >= 80):
            return CONTENT_STATUS_COMPLETE
    steps = article.get("steps")
    if _steps_are_consumer_shaped(steps) and steps:
        return CONTENT_STATUS_COMPLETE
    body = str(article.get("body") or "").strip()
    if len(body) >= 80:
        return CONTENT_STATUS_COMPLETE
    return CONTENT_STATUS_LIST_ONLY


def _has_positioned_media(value: Any) -> bool:
    if isinstance(value, Mapping):
        return bool(value.get("images")) or value.get("type") == "image" or any(
            _has_positioned_media(child) for child in value.values()
        )
    if isinstance(value, list):
        return any(_has_positioned_media(child) for child in value)
    return False


def _undersegmented_article(article: Mapping[str, Any]) -> bool:
    """True when stored content is one blob that should be re-split for display."""

    body = str(article.get("body") or "").strip()
    document = article.get("normalized_document")
    blocks = document.get("blocks") if isinstance(document, Mapping) else None
    if isinstance(blocks, list) and (
        len(blocks) >= 4 or _has_positioned_media(blocks) or has_structured_list_items(document)
    ):
        return False
    if body and (
        "\n" in body
        or re.search(
            r"(?<![A-Za-z0-9])(Condition|Technical Background|Service|Warranty)(?![A-Za-z0-9])",
            body,
        )
    ):
        return True
    steps = article.get("steps")
    if isinstance(steps, list) and len(steps) == 1 and isinstance(steps[0], Mapping):
        blob = " ".join(
            [
                str(steps[0].get("action") or ""),
                *[str(value) for value in steps[0].get("instructions") or []],
            ]
        )
        return len(blob) > 400
    return isinstance(blocks, list) and len(blocks) <= 1 and len(body) > 400


def _steps_are_consumer_shaped(steps: Any) -> bool:
    if not isinstance(steps, list) or not steps:
        return False
    first = steps[0]
    if not isinstance(first, Mapping):
        return False
    if str(first.get("kind") or "").strip():
        return False
    return bool(str(first.get("action") or "").strip() or first.get("instructions"))


def _steps_are_provider_blocks(steps: Any) -> bool:
    if not isinstance(steps, list) or not steps:
        return False
    first = steps[0]
    return isinstance(first, Mapping) and bool(str(first.get("kind") or "").strip())


def _body_from_steps(steps: list[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for index, step in enumerate(steps, start=1):
        action = _text(step.get("action"))
        if action:
            lines.append(f"{index}. {action}")
        for instruction in step.get("instructions") or []:
            text = _text(instruction)
            if text:
                lines.append(text)
    return "\n".join(lines)


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _step_action(text: str, component: str, kind: str) -> str:
    cleaned = re.sub(r"^\d+[.)]\s*", "", text).strip()
    if cleaned:
        return cleaned
    verb = "Install" if kind == "installation" else "Remove"
    return f"{verb} {_COMPONENT_TERMS.get(component, component.replace('_', ' '))}."


__all__ = [
    "CONTENT_STATUS_COMPLETE",
    "CONTENT_STATUS_LIST_ONLY",
    "article_is_content_complete",
    "build_consumer_steps",
    "normalize_procedure_article",
]
