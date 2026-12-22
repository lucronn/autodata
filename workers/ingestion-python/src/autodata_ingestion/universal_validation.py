"""Validate the structured reader copy against the retained service data."""
from collections import Counter
import re
import unicodedata

from . import procedure_rewrite_full as full
from . import workshop_quality as quality
from .article_lifecycle_types import digest_json
from .universal_article import _section, _split_intro, _vehicle_scope, extract_article, service_blocks


# Match identifiers before quantities. A suffix is part of the ID in J-35616,
# not a negative value. A missing unit, sign, tolerance or DTC suffix matters.
_UNIT = "|".join((
    r"(?:lb[f]?|oz)[ ·.-]?(?:ft|in)", r"(?:ft|in)[ ·.-]?lb[f]?",
    r"(?:da|c|m)?N[ ·.-]?m", r"kgf?[ ·.-]?(?:cm|m)", r"°\s*[FC]", r"degrees?",
    r"[mµμkM]?[AW][ ·⋅-]?h", r"thou(?:sandths?)?",
    r"[mµμkM]?(?:Hz|V|A|W|Ω|ohms?|F|H|Pa|N|K|J|s)", r"m(?:m|s|in)",
    r"(?:US |Imp )?(?:fl[ .]+oz|qt|gal|quarts?|gallons?)", r"inches|inch",
    r"lbs?", r"psi[g]?", r"miles?", r"hrs?", r"minutes?", r"seconds?",
    r"amps?|volts?", r"rpm", r"°|%|[\"″′]", *full._UNITS,
))
_VALUE = re.compile(
    r"(?<!\w)(?:[PCBU][0-3][0-9A-F]{3}(?:[:-][0-9A-F]{2})?(?!\w)"
    r"|(?=[A-Z0-9./_-]*[A-Z])(?=[A-Z0-9./_-]*[0-9])[A-Z0-9]+(?:[./_-][A-Z0-9]+)*(?!\w))"
    r"|(?:(?:[<>]=?|[≤≥±+−~≈-])\s*)?(?:\d+(?:[.,/]\d+)*|\.\d+)"
    rf"(?:\s*(?:{_UNIT})(?!\w))?", re.I,
)
_TEXT_KEYS = frozenset((
    "text", "label", "caption", "alt", "heading", "title", "items", "rows", "columns", "cells",
    "blocks", "images", "instructions", "action", "figure_layout", "labels", "lines",
))


def _source_text(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for child in node:
            yield from _source_text(child)
    elif isinstance(node, dict):
        for key, child in node.items():
            # The same authored caption can also be the alt text of this image.
            # Do not collapse a second use elsewhere, even on another figure.
            if (key == "alt" and node.get("type") == "image" and isinstance(child, str)
                    and isinstance(node.get("caption"), str) and child.strip() == node["caption"].strip()):
                continue
            if key in _TEXT_KEYS:
                yield from _source_text(child)


def _article_text(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for child in node:
            yield from _article_text(child)
    elif isinstance(node, dict):
        for key, child in node.items():
            if key not in ("schema_version", "media_ref", "ref_id", "tool_refs", "inline_specs"):
                yield from _article_text(child)


def technical_values(strings):
    """Compare literal values as multisets. A repeated limit must survive every use."""
    return Counter(
        re.sub(r"\s+", " ", match.group().strip())
        for text in strings
        for match in _VALUE.finditer(text)
    )


def _body_values(article, source_blocks):
    # Indexed identifiers can repeat tokens already present in the instructions.
    # A catalog title is evidence only when it is also an authored heading.
    fields = {k: v for k, v in article.items() if k not in ("identifiers", "title")}
    text = list(_article_text(fields))
    title = article["title"]
    if title not in text and any(b["type"] == "heading" and b.get("text") == title for b in source_blocks):
        text.append(title)
    return technical_values(text)


def checked_extraction(source, *, candidate=None, metadata=None, captured=None, expected_hash=None, origins=None):
    """Retry with complete labels before rejecting a lossy extraction.

    The source is the captured, ordered content, not the connector envelope.
    Keep the existing reader for rich structures that v1 cannot represent.
    """
    try:
        source_blocks = service_blocks(source)
        required = technical_values(_source_text(source_blocks))
        if captured is not None and captured != source:
            required |= technical_values(_source_text(service_blocks(captured)))
    except ValueError as error:
        if str(error) == "ARTICLE_SCHEMA_UNSUPPORTED":
            return None
        raise
    # Admit body evidence before adding any selected-vehicle facts or generated
    # introduction. Neither can make up for a missing value in the body.
    options = dict(metadata or {})
    context = options.pop("context", None)
    # Saved extraction metadata predating the parts-list classifier must
    # reconstruct both the original hash and the same reader field paths.
    options.setdefault("single_use_lists", False)
    document, introduction = source, None
    if candidate is not None:
        introduction, body = _split_intro(candidate)
        document = {**candidate, "blocks": body}
        if introduction is not None and not full.prose_slots(source, include_cell_blocks=True):
            # The zero-slot path prepends an exact source heading for historical
            # consumers. It is neither a summary nor newly written prose.
            if not any(b["type"] == "heading" and b["text"] == introduction for b in source["blocks"]):
                raise ValueError("ARTICLE_EXTRACTION_PROSE_MISMATCH")
            introduction = None
    missing = False
    for conservative in (False, True):
        attempt_origins = {} if origins is not None else None
        try:
            article = extract_article(
                document, source_document=source if candidate is not None else None,
                conservative=conservative, origins=attempt_origins, **options,
            )
        except ValueError as error:
            if str(error) != "ARTICLE_SCHEMA_UNSUPPORTED":
                raise
            continue
        if not article["title"]:
            return None
        if required - _body_values(article, source_blocks):
            missing = True
            continue
        _vehicle_scope(article["applicability"], context)
        if introduction:
            article["summary"] = "\n".join(filter(None, (introduction, article["summary"])))
        if expected_hash and digest_json(article) != expected_hash:
            continue
        if origins is not None:
            origins.update(attempt_origins)
        return article
    if expected_hash:
        raise ValueError("ARTICLE_EXTRACTION_BINDING_MISMATCH")
    if missing:
        raise ValueError("ARTICLE_EXTRACTION_VALUE_MISMATCH")
    return None


def _prose(article):
    """Paths identify independent wording decisions, never a pooled allowance."""
    if article.get("summary"):
        yield "summary", article["summary"]
    for i, alert in enumerate(article.get("safety_and_alerts") or ()):
        yield f"safety_and_alerts/{i}/text", alert["text"]
    for i, topic in enumerate(article.get("system_theory") or ()):
        for j, point in enumerate(topic["points"]):
            yield f"system_theory/{i}/points/{j}", point
    for key in ("service_procedures", "diagnostic_workflows"):
        for i, phase in enumerate(article.get(key) or ()):
            for j, step in enumerate(phase["steps"]):
                yield f"{key}/{i}/steps/{j}/action", step["action"]
    context = article.get("tsb_context") or {}
    for key in ("customer_concern", "root_cause"):
        if context.get(key):
            yield f"tsb_context/{key}", context[key]
    for i, part in enumerate(context.get("affected_parts") or ()):
        if part.get("description"):
            yield f"tsb_context/affected_parts/{i}/description", part["description"]


def _words(text):
    return quality._words(_VALUE.sub(" ", unicodedata.normalize("NFKC", text)))


def field_wording(source, rewritten):
    original = dict(_prose(source))
    proposed = dict(_prose(rewritten))
    if original.keys() - proposed.keys() or proposed.keys() - original.keys() - {"summary"}:
        raise ValueError("ARTICLE_EXTRACTION_PROSE_MISMATCH")
    scores = {}
    for path, text in proposed.items():
        after = _words(text)
        if path == "summary" and path not in original:
            # A generated summary must also be original relative to the source body.
            if not after:
                raise ValueError("ARTICLE_EXTRACTION_PROSE_MISMATCH")
            size = min(3, len(after))
            before = Counter()
            for passage in original.values():
                before.update(quality._phrases(_words(passage), size))
            draft = Counter(quality._phrases(after, size))
            total = draft.total()
        else:
            raw = original[path]
            if technical_values([raw]) != technical_values([text]):
                raise ValueError("ARTICLE_EXTRACTION_VALUE_MISMATCH")
            left = _words(raw)
            if not left:
                continue
            if not after:
                raise ValueError("ARTICLE_EXTRACTION_PROSE_MISMATCH")
            before, draft, total = quality._phrase_counts(left, after)
        scores[path] = (total - (before & draft).total(), total)
    return scores


def prepare_extraction(source, document, previous=None):
    """Only the captured article and vehicle may supply the applicability metadata."""
    return _prepare_extraction(source.context.descriptor, source.vehicle, source.source_document, document, previous)


def verified_extraction(checkpoint, captured, document):
    """Rebuild the same reader proof from its original vehicle and service observation."""
    extraction = checkpoint.get("universal_extraction")
    if extraction is None:
        return None
    context = captured["captured_context"]
    rebuilt = _prepare_extraction(
        context["descriptor"], context["vehicle"], captured["source_document"], document, extraction,
    )
    if extraction != rebuilt:
        raise ValueError("ARTICLE_EXTRACTION_BINDING_MISMATCH")
    return extraction


def _prepare_extraction(descriptor, vehicle, captured, document, previous):
    from .procedure_rewrite_auto import single_use_part_slots

    metadata = {key: descriptor.get(key) for key in ("title", "kind", "component", "category")}
    if previous is not None and (not isinstance(previous, dict) or not isinstance(previous.get("metadata"), dict)):
        raise ValueError("ARTICLE_EXTRACTION_BINDING_MISMATCH")
    use_parts = previous is None or previous["metadata"].get("single_use_lists") is True
    if use_parts and single_use_part_slots(document)[1]:
        metadata["single_use_lists"] = True
    scope = ("year", "model_year", "make", "model", "engine", "engine_displacement_l",
             "engine_variant", "drivetrain", "transmission")
    metadata["context"] = {k: v for k, v in vehicle.items() if k in scope}
    result = checked_extraction(document, metadata=metadata, captured=captured)
    if result is None:
        return None
    # Keep supplier text in its immutable source revision. Reconstruct the
    # extraction from the same normalized input and verify it before use.
    return {"metadata": metadata, "extraction_hash": digest_json(result)}


def immutable_prose_fields(source, *, universal_extraction, prompt_slots):
    """Find independently scored fields that the given draft must copy verbatim."""
    if not universal_extraction or not prompt_slots or _split_intro(source)[0] is not None:
        return []
    fixed = {slot["path"] for slot in prompt_slots
             if slot["required_action"] == "retain" and "required_text" not in slot}
    editable = {slot["path"] for slot in prompt_slots} - fixed
    # Callouts and protected paragraphs are outside the replacement contract.
    # A rewritten section heading could be folded into the text of an alert.
    editable_heading = False
    for index, block in enumerate(source["blocks"]):
        path = f"/blocks/{index}/text"
        protected = block["type"] == "callout" or (block["type"] == "paragraph" and block.get("protected_text") is True)
        if protected and path not in editable:
            fixed.add(path)
        elif block["type"] == "paragraph" and path not in fixed and _section(block["text"].strip()):
            editable_heading = True
    if not fixed:
        return []

    origins = {}
    article = checked_extraction(
        source, metadata=universal_extraction["metadata"], expected_hash=universal_extraction["extraction_hash"],
        origins=origins,
    )
    if article is None:
        return []
    # Generated introductions can extend summaries. For every other scored
    # passage, exact retention yields zero new phrases if it contains prose.
    return [
        field for field, text in _prose(article)
        if field != "summary" and not (editable_heading and field.startswith("safety_and_alerts/"))
        and origins.get(field) and origins[field] <= fixed and _words(text)
    ]


def field_correction_paths(source, replacements, *, universal_extraction, introduction, require_all=False):
    """Trace failed reader fields to editable leaves in the exact retained draft."""
    if not universal_extraction:
        raise ValueError("ARTICLE_EXTRACTION_BINDING_MISMATCH")
    candidate = full.render_full(
        source, {"introduction": introduction, "replacements": replacements}, include_cell_blocks=True,
    )
    origins = {}
    _, scores = reader_projection(
        {"universal_extraction": universal_extraction}, source, candidate, None, origins=origins,
    )
    editable = {row["path"] for row in replacements if row["action"] == "rewrite"}
    targets = set()
    for field, (changed, total) in (scores or {}).items():
        if changed * 100 >= quality.MIN_PERCENT * total:
            continue
        paths = editable.intersection(origins.get(field, ()))
        # A generated introduction, fixed notice or retained instruction cannot
        # be repaired with edits to a different passage.
        if require_all and not paths:
            raise ValueError("SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID")
        targets.update(paths)
    return targets


def reader_projection(checkpoint, source, candidate, revision_id, *, origins=None):
    """Return the publication fields and their independent wording measurements."""
    binding = checkpoint.get("universal_extraction")
    if binding is None:
        return {}, None
    metadata = binding["metadata"]
    original = checked_extraction(source, metadata=metadata, expected_hash=binding["extraction_hash"])
    if original is None or not binding["extraction_hash"]:
        raise ValueError("ARTICLE_EXTRACTION_BINDING_MISMATCH")
    rewritten = checked_extraction(source, metadata=metadata, candidate=candidate, origins=origins)
    if not rewritten or original["doc_type"] != rewritten["doc_type"]:
        raise ValueError("ARTICLE_EXTRACTION_PROSE_MISMATCH")
    scores = field_wording(original, rewritten)
    # A drawing or a reference alone does not grant permission to publish.
    if not scores and not (any(original["specifications"].values())
                           or any(original["tools_and_materials"].values()) or original["pinouts_and_circuits"]):
        return {}, None
    record = {"revision_id": str(revision_id), "article": rewritten}
    return {"universal_article": record}, scores
