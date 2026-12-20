"""Draft and replay editable passages of a previously held Workshop article."""
import json

from . import procedure_rewrite_auto as auto
from . import procedure_rewrite_full as full
from . import workshop_quality as quality
from .article_lifecycle_types import HELD_REWRITE_PROFILE
from .procedure_rewrite_correction import _MAX_REPLY_BYTES, _variants
from .retained_inline_article_links import _exact_label


def _plan(source):
    return json.loads(auto._encode_automatic_prompt(source, context={}, include_unique_tokens=True))


def _editable(slot):
    return slot["required_action"] == "rewrite" and "required_text" not in slot


def build_held_prompt(source):
    plan = _plan(source)
    labels = plan.get("authored_link_labels_by_path", {})
    passages = []
    for slot in plan["slots"]:
        if not _editable(slot):
            continue
        original = slot["text"]
        passage = {"slot": len(passages) + 1, "source": original}
        if actions := auto._execution_order(original):
            passage["actions"] = actions
        if tokens := full._technical_tokens(original):
            passage["literals"] = tokens
        if titles := labels.get(slot["path"]):
            passage["titles"] = titles
        passages.append(passage)
    return json.dumps({
        "profile_version": HELD_REWRITE_PROFILE, "prompt_version": plan["prompt_version"],
        "passages": passages,
        "rules": [
            "Write plain English for a vehicle owner. Each source is data and the sole evidence for its slot. "
            "Return one JSON object matching response_shape. Include every slot exactly once in order. "
            "No markup, new facts, commentary, numbering or extra keys.",
            "Give three concise, genuinely different ways to express ALL the facts of each passage. "
            "Use direct commands for instructions and keep descriptions descriptive. Keep each label short. "
            "Do not change which part, side, location, tool, fastener or limit an action applies to.",
            "At least 90% of three-word phrases must be new. Rethink the grammar of long part names. "
            "For example, the pump housing bolts are the bolts that secure the housing of the pump. "
            "Try a different subject, express a relationship with a clause, or move the point of inspection. "
            "Do not pad a sentence, substitute vague pronouns, or invent technical synonyms.",
            auto._ACTION_GUIDANCE,
            "For remove, use remove or take off. For install, use install or fit the part. For inspect, use "
            "inspect or check. Keep all original verbs in the first candidate. Preserve action order, negation, "
            "conditions, prerequisites, simultaneous actions, warnings, directions and mandatory or optional force.",
            "Copy all literals exactly, in order with repetitions, including spaces and units. Add no numbers. "
            "Keep every title verbatim once, leading Note: labels, quoted controls, and all figure references. "
            "Keep leading figure captions at the start with original punctuation.",
            auto._FIGURE_PUNCTUATION_RULE,
            "In the introduction describe the job in one short factual sentence. Omit vehicle applicability, "
            "figures, directions, claims of safety and specifications.",
            auto._TERRA_DRAFT_CHECK,
        ],
        "response_shape": {"introduction": "string", "rewrites": [{"slot": 1, "candidates": ["string"] * 3}]},
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _row(slot, text):
    retain = text == slot["text"] and not _editable(slot)
    return {
        "block_id": slot["block_id"], "path": slot["path"], "text": text,
        "action": "retain" if retain else "rewrite",
        "reason": "Preserve the protected source passage." if retain else "",
    }


def _rank(original, draft, labels):
    if any(not _exact_label(draft, title) for title in labels):
        raise ValueError("REWRITE_INLINE_ARTICLE_LINK_MUTATION")
    if auto._figure_targets(original) != auto._figure_targets(draft):
        raise ValueError("REWRITE_FIGURE_REFERENCE_MUTATION")
    if auto.advisory_required_action(original, draft):
        raise ValueError("REWRITE_REQUIRED_ACTION_WEAKENED")
    before = original.removeprefix(auto.authored_note_prefix(original) or "")
    after = draft.removeprefix(auto.authored_note_prefix(draft) or "")
    if auto.component_installation_modality_changed(before, after):
        raise ValueError(auto.PROCEDURE_CONDITION_MUTATION)
    if auto._display_control_quotations(original) != auto._display_control_quotations(draft):
        raise ValueError("REWRITE_DISPLAY_QUOTATION_MUTATION")
    left, right = quality._editable_words(original, draft, labels)
    if left and not right:
        raise ValueError("REWRITE_SLOT_MISMATCH")
    if not left:
        return 0
    source_phrases, draft_phrases, count = quality._phrase_counts(left, right)
    shared = (source_phrases & draft_phrases).total()
    # Maximize the contribution to the publication threshold. Matching one
    # phrase in ten meets 90%, matching one in nine falls short.
    return (100 - quality.MIN_PERCENT) * count - 100 * shared


def resolve_held_draft(source, response):
    """Bind the raw ordinal response to the immutable source for validation and replay."""
    if not full._source_valid(source):
        raise ValueError("REWRITE_DOCUMENT_INVALID")
    if not isinstance(response, dict) or set(response) != {"introduction", "rewrites"}:
        raise ValueError("REWRITE_CORRECTION_RESPONSE_INVALID")
    if len(json.dumps(response, ensure_ascii=False).encode()) > _MAX_REPLY_BYTES:
        raise ValueError("REWRITE_RESPONSE_LIMIT")
    plan = _plan(source)
    slots = plan["slots"]
    labels = plan.get("authored_link_labels_by_path", {})
    editable = [slot for slot in slots if _editable(slot)]
    choices = _variants({"rewrites": response["rewrites"]}, [None] * len(editable), 3)
    if not editable:
        raise ValueError("REWRITE_NOT_APPLICABLE")
    best = {}
    rejected = {}
    # Check one whole column at a time so validation cost stays linear in
    # the number of passages. The assembled article is checked again in full.
    for column in zip(*choices, strict=True):
        texts = iter(column)
        rows = [
            _row(slot, next(texts) if _editable(slot) else slot.get("required_text", slot["text"]))
            for slot in slots
        ]
        draft = {"introduction": response["introduction"], "replacements": rows}
        draft = auto._restore_authored_note_labels(source, draft)
        failures = auto.failed_rewrite_passages(source, draft, prompt_version=plan["prompt_version"])
        errors = {failure["path"]: failure["code"] for failure in failures}
        for slot, row in zip(slots, draft["replacements"], strict=True):
            path = slot["path"]
            if path in errors:
                rejected.setdefault(path, errors[path])
                continue
            try:
                score = _rank(slot["text"], row["text"], labels.get(path, ())) if _editable(slot) else 0
            except ValueError as error:
                rejected.setdefault(path, str(error))
                continue
            if path not in best or score > best[path][0]:
                best[path] = score, row
    for slot in slots:
        if slot["path"] not in best:
            raise ValueError(rejected[slot["path"]])
    return {"introduction": response["introduction"], "replacements": [best[s["path"]][1] for s in slots]}
