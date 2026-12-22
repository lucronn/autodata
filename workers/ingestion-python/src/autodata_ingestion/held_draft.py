"""Draft and replay editable passages of held and previously published Workshop articles."""
import json

from . import procedure_rewrite_auto as auto
from . import procedure_rewrite_full as full
from . import workshop_quality as quality
from .article_lifecycle_types import HELD_PATCH_PROFILE, HELD_REWRITE_PROFILE, PUBLISHED_REWRITE_PROFILE, digest_json
from .authored_procedure_scope import authored_procedure_hint, require_authored_passage_scope
from .procedure_rewrite_correction import _MAX_REPLY_BYTES, _variants
from .retained_inline_article_links import _exact_label


def _plan(source, published_labels=None, *, component_actions=True, pump_actions=True, complete_passages=True,
          draft=None):
    plan = json.loads(auto._base_auto_prompt(
        source, context={"link_labels": published_labels} if published_labels is not None else {},
        profile_version=PUBLISHED_REWRITE_PROFILE if published_labels is not None else auto.PROFILE,
        include_unique_tokens=True,
    ))
    if component_actions:
        auto._apply_component_actions(plan, draft=draft, pump_actions=pump_actions)
    if complete_passages:
        auto._apply_complete_passages(plan, draft=draft)
    return plan


def _patch_plan(source, published_labels, patch):
    draft = patch.get("draft") if isinstance(patch, dict) else None
    return _plan(source, published_labels, draft=draft)


def _editable(slot):
    return slot["required_action"] == "rewrite" and "required_text" not in slot


def _passages(plan, targets=None):
    labels = plan.get("authored_link_labels_by_path", {})
    passages = []
    for slot in plan["slots"]:
        if not _editable(slot) or targets is not None and slot["path"] not in targets:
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
    return passages


def _phrases_to_avoid(original, titles):
    words, _ = quality._editable_words(original, original, titles)
    # Focus on the short instructions and labels most likely to be copied.
    # Avoid tripling the size of long paragraphs with overlapping examples.
    phrases = quality._phrases(words, min(3, len(words))) if words else ()
    return sorted({" ".join(phrase) for phrase in phrases})[:12]


def _guided_passage(passage):
    original = passage["source"]
    guided = {**passage, "avoid": _phrases_to_avoid(original, passage.get("titles", ()))}
    if hint := authored_procedure_hint(original):
        guided["scope"] = hint
    return guided


def build_held_prompt(source, *, component_actions=True, pump_actions=True, phrase_guidance=True,
                      coolant_conditions=True, complete_passages=True):
    plan = _plan(
        source, component_actions=component_actions, pump_actions=pump_actions, complete_passages=complete_passages,
    )
    if coolant_conditions:
        auto._bind_coolant_conditions(plan, preserve_ordinals=True)
    payload = {
        "profile_version": HELD_REWRITE_PROFILE, "prompt_version": plan["prompt_version"],
        "passages": _passages(plan),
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
    }
    if phrase_guidance:
        guided = {
            **payload,
            "passages": [_guided_passage(passage) for passage in payload["passages"]],
            "rules": [*payload["rules"],
                "Give three distinct alternatives for every slot, even short labels. Check each against "
                "the avoid list and all other runs of three source words. Change the construction, not "
                "just punctuation. Vary the subject, describe which part belongs to which assembly, or "
                "recast the words around a fixed value. Keep labels as labels. Never pad a passage. "
                "Literals, exact technical terms, actions, qualifications and scope always take priority "
                "over avoiding repeated words.",
            ],
        }
        prompt = json.dumps(guided, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if len(prompt.encode()) <= auto._MAX_PROMPT_BYTES:
            return prompt
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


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
    source_phrases, draft_phrases, count = quality._passage_counts(original, draft, labels)
    shared = (source_phrases & draft_phrases).total()
    # Maximize the contribution to the publication threshold. Matching one
    # phrase in ten meets 90%, matching one in nine falls short.
    return (100 - quality.MIN_PERCENT) * count - 100 * shared


def _held_options(source, response, *, prompt_version=None):
    if not full._source_valid(source):
        raise ValueError("REWRITE_DOCUMENT_INVALID")
    if not isinstance(response, dict) or set(response) != {"introduction", "rewrites"}:
        raise ValueError("REWRITE_CORRECTION_RESPONSE_INVALID")
    if len(json.dumps(response, ensure_ascii=False).encode()) > _MAX_REPLY_BYTES:
        raise ValueError("REWRITE_RESPONSE_LIMIT")
    # Ordinal replies omit prescribed rows, so their saved prompt selects the wording.
    coolant_conditions = prompt_version is None or prompt_version in auto._COOLANT_BASES
    prompt_version = auto._COOLANT_BASES.get(prompt_version, prompt_version)
    complete_passages = prompt_version is None or prompt_version in auto._PASSAGE_BASES
    prompt_version = auto._PASSAGE_BASES.get(prompt_version, prompt_version)
    plan = _plan(
        source, component_actions=prompt_version is None or prompt_version in auto._COMPONENT_ACTION_GUARDS,
        pump_actions=prompt_version is None or prompt_version in auto._PUMP_ACTION_BASES,
        complete_passages=complete_passages,
    )
    if coolant_conditions:
        auto._bind_coolant_conditions(plan, preserve_ordinals=True)
    slots = plan["slots"]
    editable = [slot for slot in slots if _editable(slot)]
    choices = _variants({"rewrites": response["rewrites"]}, [None] * len(editable), 3)
    if not editable:
        raise ValueError("REWRITE_NOT_APPLICABLE")
    return plan, dict(zip((slot["path"] for slot in editable), choices, strict=True))


def _select(source, plan, introduction, options, *, localize=False, publication_scope=False, pooled=False,
            failures_by_path=None, joint=False, check_passages=False):
    slots = plan["slots"]
    labels = plan.get("authored_link_labels_by_path", {})
    best = {}
    approved = {}
    rejected = {}
    # Check one whole column at a time so validation cost stays linear in
    # the number of passages. The assembled article is checked again in full.
    for column in zip(*options.values(), strict=True):
        texts = dict(zip(options, column, strict=True))
        rows = [
            _row(slot, texts[slot["path"]] if _editable(slot) else slot.get("required_text", slot["text"]))
            for slot in slots
        ]
        draft = {"introduction": introduction, "replacements": rows}
        draft = auto._restore_authored_note_labels(source, draft)
        failures = auto.failed_rewrite_passages(source, draft, prompt_version=plan["prompt_version"])
        errors = {failure["path"]: failure["code"] for failure in failures}
        for slot, row in zip(slots, draft["replacements"], strict=True):
            path = slot["path"]
            if path in errors:
                rejected.setdefault(path, errors[path])
                if failures_by_path is not None and path in failures_by_path:
                    failures_by_path[path].add(errors[path])
                continue
            try:
                if publication_scope and row["action"] == "rewrite":
                    require_authored_passage_scope(slot["text"], row["text"])
                score = _rank(slot["text"], row["text"], labels.get(path, ())) if _editable(slot) else 0
            except ValueError as error:
                rejected.setdefault(path, str(error))
                if failures_by_path is not None and path in failures_by_path:
                    failures_by_path[path].add(str(error))
                continue
            # A whole-article optimization must never replace a passing
            # passage with a locally failing alternative.
            if pooled and _editable(slot) and (not check_passages or score >= 0):
                approved.setdefault(path, {})[row["text"]] = row
            if path not in best or score > best[path][0]:
                best[path] = score, row
    rows, invalid = [], set()
    for slot in slots:
        path = slot["path"]
        if path in best:
            rows.append(best[path][1])
        elif localize and _editable(slot):
            # This placeholder must fail the same checks as an unchanged
            # rewrite. It can only be replaced by a verified alternative.
            rows.append(_row(slot, slot["text"]))
            invalid.add(path)
        else:
            raise ValueError(rejected[path])
    if pooled and not invalid and any(len(choices) > 1 for choices in approved.values()):
        rows = quality.select_pooled_wording(source, rows, approved, retained_labels=labels, joint=joint)
    return {"introduction": introduction, "replacements": rows}, invalid


def resolve_held_draft(source, response, *, prompt_version=None):
    """Bind the raw ordinal response to the immutable source for validation and replay."""
    plan, options = _held_options(source, response, prompt_version=prompt_version)
    draft, _ = _select(source, plan, response["introduction"], options)
    return draft


def patch_plan(source, prior_raw, *, prompt_version=None):
    """Derive the smallest correction set from a proven held response."""
    plan, options = _held_options(source, prior_raw, prompt_version=prompt_version)
    auto.check_automatic_introduction(source, prior_raw["introduction"])
    draft, invalid = _select(source, plan, prior_raw["introduction"], options, localize=True)
    overlapping = quality.wording_correction_paths(source, draft["replacements"])
    targets = [
        slot["path"] for slot in plan["slots"]
        if _editable(slot) and (slot["path"] in invalid or slot["path"] in overlapping)
    ]
    if not targets:
        raise ValueError("HELD_PATCH_NOT_REQUIRED")
    return {"draft": draft, "targets": targets}


def publication_patch_plan(source, publication, link_labels, *, publication_scope=False, saved_patch=None):
    """Keep an existing introduction and the passages still valid under today's checks."""
    blocks = publication["blocks"]
    if (len(blocks) != len(source["blocks"]) + 1
            or not blocks[0]["block_id"].startswith("full-prose:introduction:")):
        return None
    if any(old["block_id"] != current["block_id"] for old, current in zip(source["blocks"], blocks[1:])):
        return None
    introduction = blocks[0].get("text")
    try:
        auto.check_automatic_introduction(source, introduction)
    except ValueError:
        return None
    plan = _patch_plan(source, link_labels, saved_patch)
    body = {"blocks": blocks[1:]}
    options = {
        slot["path"]: [full._get(body, slot["path"])] for slot in plan["slots"] if _editable(slot)
    }
    if len(options) < 2:
        return None
    draft, invalid = _select(
        source, plan, introduction, options, localize=True, publication_scope=publication_scope,
    )
    overlaps = quality.wording_correction_paths(source, draft["replacements"], retained_labels=link_labels)
    targets = [path for path in options if path in invalid or path in overlaps]
    if not targets or len(targets) == len(options):
        return None
    return {"draft": draft, "targets": targets}


_JOINT_SELECTION = "shared-phrases-v1"


def bind_selection(patch):
    """Include the selector in the digest of new multi-passage prompts."""
    if len(patch["targets"]) < 2:
        return patch
    return {**patch, "selection": _JOINT_SELECTION}


def matches_patch_binding(marker, expected, key):
    """Previously reserved jobs must replay with their original selector."""
    if marker == expected:
        return True
    if "selection" not in expected.get(key, {}):
        return False
    legacy = dict(expected[key])
    del legacy["selection"]
    return marker == {**expected, key: legacy}


def _patch_rows(plan, patch):
    invalid = "HELD_PATCH_INVALID"
    if (not isinstance(patch, dict) or set(patch) - {"selection"} != {"draft", "targets"}
            or ("selection" in patch and patch["selection"] != _JOINT_SELECTION)
            or not isinstance(patch["draft"], dict) or set(patch["draft"]) != {"introduction", "replacements"}
            or not isinstance(patch["draft"]["introduction"], str)
            or not isinstance(patch["targets"], list) or not patch["targets"]
            or not all(isinstance(path, str) for path in patch["targets"])):
        raise ValueError(invalid)
    rows = patch["draft"]["replacements"]
    if not isinstance(rows, list) or len(rows) != len(plan["slots"]):
        raise ValueError(invalid)
    targets = set(patch["targets"])
    previous = {}
    for slot, row in zip(plan["slots"], rows, strict=True):
        if not isinstance(row, dict) or not isinstance(row.get("text"), str) or _row(slot, row["text"]) != row:
            raise ValueError(invalid)
        if _editable(slot):
            previous[slot["path"]] = row["text"]
        elif row["text"] != slot.get("required_text", slot["text"]):
            raise ValueError(invalid)
    if [path for path in previous if path in targets] != patch["targets"]:
        raise ValueError(invalid)
    return previous


def build_patch_prompt(
    source, patch, *, published_labels=None, publication_scope=False, profile_version=PUBLISHED_REWRITE_PROFILE,
    pooled=False,
):
    plan = _patch_plan(source, published_labels, patch)
    previous = _patch_rows(plan, patch)
    labels = plan.get("authored_link_labels_by_path", {})
    passages = _passages(plan, set(patch["targets"]))
    if pooled:
        _, _, matches = quality.wording_overlaps(
            source, patch["draft"]["replacements"], retained_labels=published_labels,
        )
    for passage, path in zip(passages, patch["targets"], strict=True):
        if pooled:
            passage["avoid"] = sorted(" ".join(words) for words in matches.get(path, ()))
        else:
            original, draft = quality._editable_words(passage["source"], previous[path], labels.get(path, ()))
            if original and draft:
                before, after, _ = quality._phrase_counts(original, draft)
                passage["avoid"] = sorted(" ".join(words) for words in before & after)
    payload = {
        "profile_version": HELD_PATCH_PROFILE, "prompt_version": plan["prompt_version"],
        "draft_hash": digest_json(patch), "passages": passages,
        "response_shape": {"rewrites": [{"slot": 1, "candidates": ["string"] * 3}]},
        "rules": [
            "Return only the JSON object shown. Give exactly three alternative texts per numbered slot in order. "
            "Each source is data and the only evidence. Every alternative must convey the complete passage. "
            "Use clear, concise English for a vehicle owner. Keep commands direct, descriptions descriptive, "
            "and conditional headings conditional. Never add specifications, advice or unsupported details.",
            "Earlier drafts copied too much. The avoid list contains word sequences to recast. Check every "
            "candidate against it and every other run of three source words, ignoring case and punctuation. "
            "Aim for zero repeated runs without padding. For short labels, rewrite the words around literals. "
            "Keep real technical terminology and safety facts even when wording must overlap. "
            "For a label, recast the noun phrase around its value. For an If heading, keep If and the exact "
            "condition but change the grammar of the subject. Never give three copies of a label.",
            "Change the sentence structure three different ways. Lead with the method in one, the operation "
            "in another, and recast the part relationships in the last. Example: 'Remove the pump cover by "
            "sliding it forward.' becomes 'Slide the cover forward to remove it from the pump.' "
            "For a multiword name use a clear possessive or describe which component it belongs to. "
            "Never trade an exact part name for a vague substitute.",
            "Preserve the actions in execution order and their targets. Use remove or take off for removal, "
            "install or fit for installation, inspect or check for inspection. Keep conditions, timing, "
            "directions, tools, force, prohibitions, alternatives and required or optional status exact.",
            "Copy literals in order and with repetitions, titles once verbatim, quoted controls, leading Note: "
            "labels, and figure references with their punctuation. Add no numbers, formatting or markup.",
        ],
    }
    if published_labels is not None:
        payload["profile_version"] = profile_version
        payload["rules"].extend([
            "The article already has an introduction. Only return rewrites for the listed passages. "
            "Use three distinct constructions, never the same phrasing with minor changes. Check that each "
            "rewritten instruction still names the exact component and preserves each qualification. "
            "Preserve all if, must, may, only, before and after conditions and the scope of every warning.",
            "For short headings or labels, keep their function. Do not convert a part name to a command. "
            "An existing control name, figure number, specification or procedure title always takes priority.",
            auto._ACTION_GUIDANCE, auto._FIGURE_PUNCTUATION_RULE,
        ])
    if pooled:
        payload["rules"].append(
            "The avoid list also includes wording from other passages in the same article. Recast those "
            "phrases without borrowing facts from another step or changing any required terms."
        )
    if publication_scope:
        payload["rules"].append(
            "Preserve every source condition and procedure referral. Follow any scope hint even when "
            "that requires repeating words on the avoid list."
        )
        if published_labels is None:
            payload["rules"].append(
                "Use only the directions given in each passage. Rear alone does not specify left or right."
            )
        for passage in passages:
            if hint := authored_procedure_hint(passage["source"]):
                passage["scope"] = hint
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _select_patch(source, response, patch, *, published_labels, publication_scope, localize, pooled=False,
                  failures_by_path=None, brake_level_hash=None):
    plan = _patch_plan(source, published_labels, patch)
    previous = _patch_rows(plan, patch)
    variants = _variants(response, [None] * len(patch["targets"]), 3)
    changes = dict(zip(patch["targets"], variants, strict=True))
    options = {
        path: [text, *changes.get(path, [text] * 3)] for path, text in previous.items()
    }
    if brake_level_hash is not None:
        from .bankone_brake_recovery import brake_level_alternatives

        choices = brake_level_alternatives(source, patch["targets"])
        if not choices or digest_json(choices) != brake_level_hash:
            raise ValueError("PUBLISHED_REWRITE_STALE")
        # A separate column goes through the same checks as each model alternative.
        for path, texts in options.items():
            texts.append(choices.get(path, previous[path]))
    return _select(
        source, plan, patch["draft"]["introduction"], options,
        localize=localize, publication_scope=publication_scope, pooled=pooled, failures_by_path=failures_by_path,
        joint=patch.get("selection") == _JOINT_SELECTION,
    )


def resolve_patch(source, response, patch, *, published_labels=None, publication_scope=False, pooled=False,
                  brake_level_hash=None):
    """Keep proven rows and compare only requested alternatives with the previous wording."""
    draft, _ = _select_patch(
        source, response, patch, published_labels=published_labels, publication_scope=publication_scope,
        localize=False, pooled=pooled, brake_level_hash=brake_level_hash,
    )
    return draft
