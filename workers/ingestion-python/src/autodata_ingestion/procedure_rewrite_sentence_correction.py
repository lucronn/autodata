"""Correct a retained draft in one passage round and one sentence round."""

from hashlib import sha256
from itertools import islice, product
import json
import re

from . import procedure_rewrite_auto as auto
from . import procedure_rewrite_full as full
from . import workshop_quality as quality
from .article_lifecycle_types import digest_json
from .procedure_rewrite_correction import (
    CorrectionResult, _MARKER, _MAX_PROMPT_BYTES, _MAX_REPLY_BYTES, _apply_variants,
    _initial_draft, _mask_literals, _passage_errors, _replay_transcript, _validated_document, _variants,
    rebuild_retained_correction,
)
from .procedure_rewrite_recovery import _PART, _REFERENCE, _equivalent_wording, _plain_label


SENTENCE_CORRECTION_METHOD = "source-bound-sentence-correction-v1"
STANDALONE_NOTE_CORRECTION_METHOD = "source-bound-sentence-correction-v2"
TERRA_SENTENCE_CORRECTION_METHOD = "source-bound-sentence-correction-v3"
POOLED_TERRA_SENTENCE_CORRECTION_METHOD = "source-bound-sentence-correction-v4"
OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD = "source-bound-sentence-correction-v5"
MISSING_PROSE_CORRECTION_METHOD = "source-bound-sentence-correction-v6"
FIELD_TERRA_SENTENCE_CORRECTION_METHOD = "source-bound-sentence-correction-v7"
PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD = "source-bound-sentence-correction-v8"
TERRA_DRAFT_METHODS = (TERRA_SENTENCE_CORRECTION_METHOD, MISSING_PROSE_CORRECTION_METHOD)
POOLED_TERRA_SENTENCE_CORRECTION_METHODS = (
    POOLED_TERRA_SENTENCE_CORRECTION_METHOD, OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD,
    PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD,
)
WORDING_CORRECTION_METHODS = (*POOLED_TERRA_SENTENCE_CORRECTION_METHODS, FIELD_TERRA_SENTENCE_CORRECTION_METHOD)
TERRA_SENTENCE_CORRECTION_METHODS = (*TERRA_DRAFT_METHODS, *WORDING_CORRECTION_METHODS)
SENTENCE_CORRECTION_METHODS = (
    SENTENCE_CORRECTION_METHOD, STANDALONE_NOTE_CORRECTION_METHOD, *TERRA_SENTENCE_CORRECTION_METHODS,
)
_TERRA_WORDING_RULE = (
    "Rebuild each editable sentence so at least 90% of three-word phrases are new. "
    "Check every run of three words for overlap. Keep the exact technical terms, figure references, "
    "and timing conditions even when they limit rewording. Do not pad short instructions."
)
_OVERLAP_RULE = (
    "Each wording_feedback entry covers the listed slots. Use only each slot's own source or statement for facts. "
    "The draft is editing context. Its repeated_phrases match this or another step in the article, even across "
    "punctuation or technical values. Recast each avoidable match without moving facts between steps. "
    "Shift the inspection point, recast a possessive, or turn a chain of part names into a clause. "
    "For example, 'Remove the pump cover bolts.' can become 'Remove the bolts that secure the cover on the pump.' "
    "For a cover removal, 'Take the cover off the pump.' may match a neighboring step. Try 'Take the pump cover "
    "off.' Keep exact part names, required titles and qualifiers. Use three distinct sentence structures. "
    "Never invent a relationship or replace a named component with a vague synonym."
)
SENTENCE_RECOVERY_METHOD = "source-bound-sentence-recovery-v1"
SENTENCE_INSTRUCTION_RECOVERY_METHOD = "source-bound-sentence-recovery-v2"
SENTENCE_TOOL_RECOVERY_METHOD = "source-bound-sentence-recovery-v3"
SENTENCE_SERVICE_PROCEDURE_RECOVERY_METHOD = "source-bound-sentence-recovery-v4"
MAX_SENTENCE_CORRECTION_CALLS = 2
_MAX_STATEMENTS = 60
_MAX_COMBINATIONS = 27
_ALTERNATIVES = 3
_CONDITIONAL_INSTALLATION = re.compile(
    r"(?P<condition>If [^,.;!?]{1,85}),? check to make sure "
    r"(?P<subject>the [^,.;!?]{1,95}?) is installed\.", re.I,
)
_NOUN_PHRASE = r"[\w-]+(?: [\w-]+){0,8}"
_WIRING_EXPLANATION = re.compile(
    rf"(?P<subject>{_NOUN_PHRASE}) are not wired to (?P<target>the {_NOUN_PHRASE}), thus "
    rf"the (?P<component>{_NOUN_PHRASE}) does not communicate directly on a (?P<network>{_NOUN_PHRASE})\."
)
_HARNESS_CONNECTION = re.compile(
    rf"(?P<owner>{_PART}) Wiring Harness ?(?P<harness>{_REFERENCE}) *@ *"
    rf"(?P<target>{_PART}) ?(?P<reference>{_REFERENCE}) *» *(?P<action>Connect|Disconnect)",
    re.I,
)
_LINKED_REMOVAL = re.compile(
    rf"(?P<part>{_PART}) ?(?P<reference>{_REFERENCE}) *» *Remove— *(?P<title>{_PART} Replacement)",
    re.I,
)
_ASSEMBLY_REMOVAL = re.compile(
    rf"Remove the (?P<first>{_PART}) and (?:the )?(?P<second>{_PART}) "
    rf"as an assembly (?P<reference>{_REFERENCE})\.",
    re.I,
)
_LOOSEN_THEN_SLIDE = re.compile(
    rf"Loosen the (?P<screw>(?P<tool>[A-Z]{{2,5}}-[0-9]{{4,6}}) {_PART} screw {_REFERENCE}), then slide "
    rf"the (?P<part>{_PART}) of the (?P<assembly>(?P=tool) {_PART} {_REFERENCE}) "
    rf"away from the (?P<target>{_PART})\.",
    re.I,
)
_TOOL_INSTALLATION = re.compile(
    rf"Install the (?P<tool>(?:{_PART} )?(?:wrench|socket)) (?P<reference>{_REFERENCE}) "
    rf"to the (?P<target>{_PART})\.",
    re.I,
)
_COVER_REMOVAL = re.compile(
    r"Remove the bolts, pin-type retainer and the (?P<cover>(?:LH|RH) cowl cover)\."
)
_HARNESS_RETAINER_REMOVAL = re.compile(
    rf"Disconnect the (?P<harness>{_PART} harness) pin-type retainers, remove the fasteners and bracket\."
)
_SERVICE_TOOL_ID = r"[0-9]{3}-[A-Z0-9]{2,8}(?:-[0-9]{2,3})?"
_ENGINE_SUPPORT = re.compile(
    rf"Using the feet from (?P<feet>{_SERVICE_TOOL_ID}) and the car bar adapters "
    rf"(?P<adapters>{_SERVICE_TOOL_ID}) assemble them on the (?P<bar>{_SERVICE_TOOL_ID}) "
    r"engine support bar and support the engine\. "
    r"Install Special Service Tool: (?P=bar) (?P<bar_label>Support Bar, Engine)\. "
    r"Install Suggested Tool: (?P=adapters) (?P<adapter_label>Adapter, Car-Bar)\. "
    r"Tool shown or a commercially available equivalent can be used\., (?P=feet) (?P=bar_label)\. "
    r"Tool shown or a commercially available equivalent can be used\."
)
_SECTION_REFERENCE = (
    r"(?P<reference>(?P<title>[A-Za-z0-9][A-Za-z0-9 -]{0,96}) "
    r"\([0-9]{3}-[0-9]{2} [A-Za-z0-9 -]{1,96}, (?:General Procedures|Removal and Installation)\))"
)
_CLEAN_SURFACE_REFERENCE = re.compile(
    rf"Make sure that the mating surface is clean and free of foreign material\. Refer to: {_SECTION_REFERENCE}\."
)
_INSTALLATION_REFERENCE = re.compile(
    rf"Install the (?P<part>{_PART})\. Refer to: {_SECTION_REFERENCE}\."
)
_FINGER_TIGHT_OIL_PAN = re.compile(
    r"(?P<note>(?i:note):) Only tighten the bolts finger tight at this stage\. Install the oil pan and the bolts\."
)
_COPY_REJECTIONS = {"REWRITE_UNCHANGED", "REWRITE_PROSE_TOO_SIMILAR"}


def first_draft_sentence_correction_method(source, prompt_version):
    if auto._keeps_authored_note_labels(prompt_version) and auto._standalone_note_labels(
        full.prose_slots(source, include_cell_blocks=True)
    ):
        return STANDALONE_NOTE_CORRECTION_METHOD
    return SENTENCE_CORRECTION_METHOD


def _statement_facts(text):
    return {
        "action_words": [match.group() for match in auto._action_matches(text)],
        "ordered_action_groups": auto._execution_order(text),
        "directions": auto._direction_labels(text),
    }


def _preserves_conditional_installation(source, wording):
    source_sentences = auto._SENTENCES.split(source)
    conditions = [
        (index, match)
        for index, text in enumerate(source_sentences)
        if (match := _CONDITIONAL_INSTALLATION.fullmatch(text.strip())) is not None
    ]
    if not conditions:
        return True
    sentences = auto._SENTENCES.split(wording)
    if len(sentences) != len(source_sentences):
        return False
    for index, match in conditions:
        condition = r"(?i:if)" + re.escape(match["condition"][2:])
        subject = re.escape(match["subject"])
        inspection = rf"(?i:check to (?:confirm|make sure)|confirm|verify)(?: that)? {subject} (?i:is installed)"
        if re.fullmatch(rf"(?:{condition},? {inspection}|{inspection},? {condition})\.", sentences[index].strip()) is None:
            return False
    return True


def require_terra_first_draft_targets(source, response, *, preserve_notes, require_blank=False,
                                      universal_extraction=None, check_passages=False):
    """Admit a new correction only when it can edit the original first-draft slots."""
    rejected = "SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID"
    _, slots, draft = _initial_draft(
        source, response, preserve_notes=preserve_notes, retain_standalone_notes=preserve_notes,
        allow_blank_rewrites=require_blank,
    )
    # A second round can select additional overlapping prose. Neither round
    # may target a protected label or a passage with prescribed wording.
    original = json.loads(auto.build_auto_prompt(source, context={}))["slots"]
    for slot, first in zip(slots, original, strict=True):
        if (slot["block_id"] != first["block_id"] or slot["path"] != first["path"]
                or slot["required_action"] != first["required_action"] or "required_text" in first):
            raise ValueError(rejected)
    method = TERRA_SENTENCE_CORRECTION_METHOD
    if check_passages:
        method = PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD
    elif universal_extraction is not None:
        method = FIELD_TERRA_SENTENCE_CORRECTION_METHOD
    targets = _correction_targets(source, slots, draft, method, universal_extraction)
    if not targets or (require_blank and not any(
        not response["replacements"][index]["text"].strip() for index in targets
    )):
        raise ValueError(rejected)


def _remaining_passage_errors(source, slots, draft):
    failures = _passage_errors(source, slots, draft)
    for index, (slot, row) in enumerate(zip(slots, draft["replacements"], strict=True)):
        if slot["required_action"] != "rewrite":
            continue
        if _MARKER.findall(row["text"]) != _MARKER.findall(slot["text"]):
            failures[index] = "REWRITE_TECHNICAL_MUTATION"
        elif not _preserves_conditional_installation(slot["text"], row["text"]):
            failures[index] = "REWRITE_QUALIFIER_MUTATION"
    return dict(sorted(failures.items()))


def terra_draft_method(response):
    """Pin the scoring plan before dispatch so older correction transcripts still replay."""
    for row in response["replacements"]:
        if isinstance(row, dict) and row.get("action") == "rewrite":
            text = row.get("text")
            if isinstance(text, str) and text.strip() and not quality._words(text):
                return MISSING_PROSE_CORRECTION_METHOD
    return TERRA_SENTENCE_CORRECTION_METHOD


def _correction_targets(source, slots, draft, method, universal_extraction=None):
    failures = _remaining_passage_errors(source, slots, draft)
    if method not in TERRA_SENTENCE_CORRECTION_METHODS:
        return failures
    if method in (FIELD_TERRA_SENTENCE_CORRECTION_METHOD, PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD):
        # Reopen only mechanically valid drafts. Rebuild the same paths used
        # at publication, including the whole-article check for ordered prose.
        if failures or (method == FIELD_TERRA_SENTENCE_CORRECTION_METHOD and not universal_extraction):
            raise ValueError("SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID")
        restored = auto._restore_authored_note_labels(source, draft)
        if method == PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD:
            paths = quality.wording_correction_paths(source, restored["replacements"], check_passages=True)
        else:
            from .universal_validation import field_correction_paths

            paths = field_correction_paths(
                source, restored["replacements"], introduction=restored["introduction"],
                universal_extraction=universal_extraction, require_all=True,
            )
        return {i: quality.WORDING_LOW for i, slot in enumerate(slots)
                if slot["required_action"] == "rewrite" and slot["path"] in paths}
    rows = draft["replacements"]
    scoring_rows = rows
    if method == MISSING_PROSE_CORRECTION_METHOD:
        # A bare number or punctuation has no phrases. Count its source as
        # copied for planning only. It must still pass the original rejection.
        scoring_rows = list(rows)
        for index in failures:
            row = rows[index]
            if not quality._words(row["text"]):
                scoring_rows[index] = {**row, "text": slots[index]["text"]}
    try:
        copied = quality.wording_correction_paths(source, scoring_rows)
    except ValueError as error:
        # A missing prose passage must be repaired before it can be scored.
        if not failures or str(error) != "REWRITE_SLOT_MISMATCH":
            raise
        copied = set()
    for index, (slot, row) in enumerate(zip(slots, rows, strict=True)):
        if slot["required_action"] != "rewrite":
            continue
        if auto._figure_targets(slot["text"]) != auto._figure_targets(row["text"]):
            failures[index] = "REWRITE_FIGURE_REFERENCE_MUTATION"
        elif slot["path"] in copied:
            failures.setdefault(index, quality.WORDING_LOW)
    return dict(sorted(failures.items()))


def _rank_alternatives(slot, options, draft_row, rejection):
    """Try the least copied prose first. The usual passage checks decide eligibility."""
    original = slot["text"]
    if rejection == quality.WORDING_LOW:
        options = [draft_row["text"], *options]

    figures = auto._figure_targets(original)
    eligible = [text for text in options if text and auto._figure_targets(text) == figures]
    return sorted(eligible, key=lambda text: quality.shared_phrase_count(original, text))


def _apply_wording(source, draft, proposals, method):
    """Validate alternatives in their article context before choosing wording."""
    from .held_draft import _editable, _plan, _select

    plan = _plan(source)
    rows = draft["replacements"]
    options = {}
    for index, slot in enumerate(plan["slots"]):
        if _editable(slot):
            original = rows[index]["text"]
            options[slot["path"]] = [original, *(text for text in proposals.get(index, ()) if text)]
    # The scoped selector validates a column at a time. Keep the incumbent
    # available in every column where this step has no further alternative.
    width = max(map(len, options.values()))
    for choices in options.values():
        choices.extend([choices[0]] * (width - len(choices)))
    selected, _ = _select(
        source, plan, draft["introduction"], options, publication_scope=True,
        pooled=method in POOLED_TERRA_SENTENCE_CORRECTION_METHODS,
        check_passages=method == PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD,
    )
    for index in proposals:
        text = selected["replacements"][index]["text"]
        if text != rows[index]["text"]:
            rows[index].update(action="rewrite", text=text, reason="Distinct source-bound prose.")


def _bound_wording(source, wording):
    return (wording is not None
            and _MARKER.findall(wording) == _MARKER.findall(source)
            and _preserves_conditional_installation(source, wording))


def _wording_feedback(source, draft, groups, *, per_field=False):
    """One draft can cover several statement slots. Keep the publication scorer's exact phrase boundaries."""
    rows = draft["replacements"]
    if per_field:
        from .universal_validation import _words

        matches = {}
        for row in rows:
            before, after = _words(full._get(source, row["path"])), _words(row["text"])
            if before and after:
                left, right, _ = quality._phrase_counts(before, after)
                matches[row["path"]] = left.keys() & right.keys()
    else:
        _, _, matches = quality.wording_overlaps(source, rows)
    feedback = []
    start = 1
    for index, count in groups:
        row = rows[index]
        if phrases := matches.get(row["path"]):
            feedback.append({
                "slots": list(range(start, start + count)),
                "draft": row["text"],
                "repeated_phrases": sorted(" ".join(words) for words in phrases),
            })
        start += count
    return feedback


def _request(payload, complete_json, exchanges, *, correction_method, source, draft, groups):
    if correction_method in TERRA_SENTENCE_CORRECTION_METHODS:
        payload["rules"].append(_TERRA_WORDING_RULE)
    shape = {"rewrites": [{"slot": "integer", "candidates": ["string"] * _ALTERNATIVES}]}
    if payload.get("revise_introduction"):
        shape["introduction"] = "string"
        payload["rules"].append(
            "Include one short descriptive introduction based only on these source passages. "
            "Name the topic as the subject of the sentence. Omit instructions, technical values and generic lead-ins."
        )
    request = {"method": correction_method, "response_shape": shape, **payload}

    def encode():
        return json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    if correction_method in (
        FIELD_TERRA_SENTENCE_CORRECTION_METHOD, OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD,
        PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD,
    ):
        per_field = correction_method == FIELD_TERRA_SENTENCE_CORRECTION_METHOD
        request["wording_feedback"] = _wording_feedback(source, draft, groups, per_field=per_field)
        request["rules"].append(
            "Each field is scored independently. Recast the repeated phrases in wording_feedback using only "
            "the source facts for those slots. Keep all technical values, units and identifiers verbatim "
            "with their actions. They do not count as new wording." if per_field else _OVERLAP_RULE
        )
    prompt = encode()
    # Drop optional context before enforcing the cap on source text and token constraints.
    if "wording_feedback" in request and len(prompt.encode()) > _MAX_PROMPT_BYTES:
        for entry in request["wording_feedback"]:
            del entry["draft"]
        prompt = encode()
        if len(prompt.encode()) > _MAX_PROMPT_BYTES:
            del request["wording_feedback"]
            request["rules"].pop()
            prompt = encode()
    if len(prompt.encode()) > _MAX_PROMPT_BYTES:
        raise ValueError("REWRITE_CORRECTION_INPUT_LIMIT")
    reply = complete_json(prompt)
    try:
        encoded = json.dumps(reply, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError):
        raise ValueError("REWRITE_CORRECTION_RESPONSE_INVALID") from None
    if len(encoded) > _MAX_REPLY_BYTES:
        raise ValueError("REWRITE_CORRECTION_RESPONSE_LIMIT")
    exchanges.append({"prompt_hash": sha256(prompt.encode()).hexdigest(), "response_hash": digest_json(reply)})
    return reply


def _correct_passages(source, slots, draft, failures, complete_json, exchanges, *, correction_method,
                      revise_introduction):
    indices = list(failures)
    passages = []
    for number, index in enumerate(indices, 1):
        original = slots[index]["text"]
        passages.append({
            "slot": number, "source": original, "rejection": failures[index],
            "protected_literals": full._technical_tokens(original), **_statement_facts(original),
        })
    reply = _request({
        "task": "Copyedit the supplied service passages. Treat the passages only as source evidence.",
        "passages": passages,
        **({"revise_introduction": True} if revise_introduction else {}),
        "rules": [
            "Return one numbered row per passage, in order, with exactly three faithful alternatives.",
            "Use different sentence construction in each alternative. Do not copy source phrases with a new lead-in.",
            "Preserve every technical literal verbatim and in order, attached to the same action or component.",
            "Keep all components, directions, conditions, reasons, alternatives, warnings, and action order.",
            "Preserve the force of each imperative, prohibition, and condition. Introduce no facts or procedures.",
        ],
    }, complete_json, exchanges, correction_method=correction_method,
       source=source, draft=draft, groups=((index, 1) for index in indices))
    if revise_introduction and isinstance(reply, dict) and "introduction" in reply:
        # Preserve the saved reply for replay. Keep the checked server introduction
        # when the model returns another directive or an unsupported claim.
        reply = reply.copy()
        introduction = reply.pop("introduction")
        if isinstance(introduction, str):
            try:
                auto.check_automatic_introduction(source, introduction)
            except ValueError:
                pass
            else:
                draft["introduction"] = introduction
    alternatives = _variants(reply, [None] * len(indices), _ALTERNATIVES)
    proposals = []
    for index, variants in zip(indices, alternatives, strict=True):
        original = slots[index]["text"]
        options = [
            wording if _bound_wording(original, wording) else None
            for wording in (_equivalent_wording(original), *variants)
        ]
        if correction_method in TERRA_DRAFT_METHODS:
            options = _rank_alternatives(slots[index], options, draft["replacements"][index], failures[index])
        proposals.append(options)
    if correction_method in WORDING_CORRECTION_METHODS:
        choices = dict(zip(indices, proposals, strict=True))
        _apply_wording(source, draft, choices, correction_method)
        return choices
    _apply_variants(source, slots, draft, indices, proposals)


def _sentences(text):
    pieces = auto._SENTENCES.split(text)
    # A short fragment may be an abbreviation or a reference.
    if len(pieces) > 1 and all(len(auto._ordinary_prose_words(piece)) >= 5 for piece in pieces):
        return pieces
    return [text]


def _conditional_equivalent(statement):
    match = _CONDITIONAL_INSTALLATION.fullmatch(statement.strip())
    if match is None:
        return None
    condition = match["condition"]
    return f'Check to confirm {match["subject"]} is installed {condition[:1].lower()}{condition[1:]}.'


def _wiring_equivalent(statement):
    match = _WIRING_EXPLANATION.fullmatch(statement)
    if match is None:
        return None
    return (f'{match["subject"]} lack wiring to {match["target"]}, so the {match["component"]} '
            f'has no direct communication on a {match["network"]}.')



def _instruction_equivalent(statement):
    if match := _HARNESS_CONNECTION.fullmatch(statement):
        owner, target = match["owner"], match["target"]
        # A directional label could describe the harness or its owner.
        if all(_plain_label(label) and not auto._direction_labels(label) for label in (owner, target)):
            action = match["action"].capitalize()
            relation = "from" if action == "Disconnect" else "to"
            return (
                f'{action} wiring harness {match["harness"]} for the {owner} '
                f'{relation} the {target} {match["reference"]}.'
            )
    if match := _LINKED_REMOVAL.fullmatch(statement):
        part, title = match["part"], match["title"]
        if _plain_label(part) and title.casefold() == f"{part} Replacement".casefold():
            return f'Remove the component identified by {match["reference"]} using the steps in {title}.'
    if match := _ASSEMBLY_REMOVAL.fullmatch(statement):
        first, second = match["first"], match["second"]
        if _plain_label(first) and _plain_label(second):
            return (
                f'Remove assembly {match["reference"]} in one piece, '
                f"keeping the {first} together with the {second}."
            )
    if match := _LOOSEN_THEN_SLIDE.fullmatch(statement):
        if all(_plain_label(match[label]) for label in ("screw", "part", "assembly", "target")):
            return (
                f'Loosen the {match["screw"]} first. Then move the {match["part"]} of the {match["assembly"]} '
                f'by sliding it away from the {match["target"]}.'
            )
    return None


def _statement_options(source, alternatives):
    def acceptable(wording):
        return (_bound_wording(source, wording)
                and full._technical_tokens(wording) == full._technical_tokens(source)
                and auto._execution_order(wording) == auto._execution_order(source)
                and auto._direction_scope(wording) == auto._direction_scope(source)
                and not auto._near_copy(source, wording, check_sentences=True))

    return list(dict.fromkeys(
        wording for wording in (*alternatives, _conditional_equivalent(source)) if acceptable(wording)
    ))


def _statement_variants(reply, texts, literals):
    rows = _variants(reply, [None] * len(texts), _ALTERNATIVES)
    for text, choices, tokens in zip(texts, rows, literals, strict=True):
        if tokens is None:
            yield choices
            continue
        restored = []
        for wording in choices:
            markers = _MARKER.findall(wording)
            if markers == list(tokens):
                restored.append(_MARKER.sub(lambda match: tokens[match.group()], wording))
            elif not markers and full._technical_tokens(wording) == full._technical_tokens(text):
                restored.append(wording)
            else:
                restored.append(None)
        yield restored


def _combined_options(original, options):
    combined = (" ".join(parts) for parts in islice(product(*options), _MAX_COMBINATIONS))
    return [wording for wording in combined if _bound_wording(original, wording)]


def _statement_groups(slots, failures):
    return {index: _sentences(slots[index]["text"]) for index in failures}


def _second_round(slots, failures):
    groups = _statement_groups(slots, failures)
    # Reserve complete passages for errors that prevent validation. Extra
    # originality targets may use only the remaining space, in source order.
    available = _MAX_STATEMENTS - sum(len(parts) for i, parts in groups.items() if failures[i] != quality.WORDING_LOW)
    if available < 0:
        raise ValueError("REWRITE_CORRECTION_INPUT_LIMIT")
    selected = {}
    for index, parts in groups.items():
        if failures[index] == quality.WORDING_LOW:
            if len(parts) > available:
                continue
            available -= len(parts)
        selected[index] = parts
    return selected


def prior_statement_overflow(source, previous, *, attempts, preserve_notes):
    """Replay a saved Terra passage round before the original all-or-nothing statement limit."""
    if len(attempts) != 1:
        return False
    method = TERRA_SENTENCE_CORRECTION_METHOD
    first = rebuild_retained_correction(
        source, previous, attempts=attempts, preserve_notes=preserve_notes, model_call_budget=1, method=method,
    )
    _, slots, _ = _initial_draft(
        source, previous, preserve_notes=preserve_notes, retain_standalone_notes=preserve_notes,
        allow_blank_rewrites=True,
    )
    failures = _correction_targets(source, slots, first.response, method)
    return sum(map(len, _statement_groups(slots, failures).values())) > _MAX_STATEMENTS


def _correct_sentences(source, slots, draft, failures, complete_json, exchanges, *, recover, correction_method,
                       passage_choices):
    groups, texts, literals, statements = [], [], [], []
    selected = _second_round(slots, failures)
    if not selected:
        return {}
    for index, pieces in selected.items():
        groups.append((index, len(pieces)))
        texts.extend(pieces)
        for text in pieces:
            masked, tokens = _mask_literals(text)
            literals.append(tokens)
            statements.append({
                "slot": len(statements) + 1,
                "statement": text if masked is None else masked,
                **_statement_facts(text),
            })
    reply = _request({
        "task": "Copyedit each service statement using only the supplied source.",
        "statements": statements,
        "rules": [
            "Return one numbered row per statement, in order, with exactly three faithful alternatives.",
            "Change the clause structure of every sentence. Use concise equivalent wording for a short label.",
            "Keep every condition, warning, qualifier, action, component, direction, and original action order.",
            "Preserve whether a condition holds or an action is required, optional, or forbidden.",
            "Copy all [TOKENn] markers once in order, with the original action or component.",
            "Introduce no new procedures or facts.",
        ],
    }, complete_json, exchanges, correction_method=correction_method, source=source, draft=draft, groups=groups)
    variants = _statement_variants(reply, texts, literals)
    options = [_statement_options(text, rows) for text, rows in zip(texts, variants, strict=True)]
    recovery = {}
    pooled = {}
    offset = 0
    for index, count in groups:
        original = slots[index]["text"]
        group = options[offset:offset + count]
        bounded = _combined_options(original, group)
        if correction_method in (OVERLAP_TERRA_SENTENCE_CORRECTION_METHOD, PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD):
            # An earlier alternative can become the best whole-article choice after a neighboring edit.
            # Recheck it with the new candidates under the same scope and technical guards.
            bounded = list(dict.fromkeys(text for text in (*bounded, *passage_choices.get(index, ())) if text))
        if bounded and correction_method in WORDING_CORRECTION_METHODS:
            pooled[index] = bounded
        elif bounded:
            if correction_method in TERRA_DRAFT_METHODS:
                bounded = _rank_alternatives(slots[index], bounded, draft["replacements"][index], failures[index])
            _apply_variants(source, slots, draft, [index], [bounded])
        if recover:
            for position, text in enumerate(texts[offset:offset + count]):
                wording = _wiring_equivalent(text)
                if wording and wording in _statement_options(text, [wording]):
                    recovery[index] = _combined_options(
                        original, [*group[:position], [wording], *group[position + 1:]],
                    )
                    break
        offset += count
    if pooled:
        _apply_wording(source, draft, pooled, correction_method)
    return recovery


def correct_sentence_draft(source, previous, *, complete_json, model_call_budget, preserve_notes=False,
                           correction_method=SENTENCE_CORRECTION_METHOD, universal_extraction=None):
    """Keep valid retained prose and correct failed passages with at most two calls."""
    return _correct_sentence_draft(
        source, previous, complete_json=complete_json, model_call_budget=model_call_budget,
        preserve_notes=preserve_notes, correction_method=correction_method, universal_extraction=universal_extraction,
    )


def _validate_sentence_draft(source, slots, draft, version):
    document, error_code = _validated_document(source, slots, draft, version)
    if document is not None and (failures := _remaining_passage_errors(source, slots, draft)):
        return None, next(iter(failures.values()))
    return document, error_code


def _correct_sentence_draft(source, previous, *, complete_json, model_call_budget, recover=False, preserve_notes=False,
                            correction_method=SENTENCE_CORRECTION_METHOD, universal_extraction=None):
    if type(model_call_budget) is not int or not 1 <= model_call_budget <= MAX_SENTENCE_CORRECTION_CALLS:
        raise ValueError("REWRITE_CORRECTION_BUDGET_INVALID")
    if correction_method not in SENTENCE_CORRECTION_METHODS or (
        correction_method == STANDALONE_NOTE_CORRECTION_METHOD and not preserve_notes
    ):
        raise ValueError("REWRITE_CORRECTION_EVIDENCE_INVALID")
    version, slots, draft = _initial_draft(
        source, previous, preserve_notes=preserve_notes,
        allow_blank_rewrites=correction_method in TERRA_DRAFT_METHODS,
        retain_standalone_notes=preserve_notes and correction_method in (
            STANDALONE_NOTE_CORRECTION_METHOD, *TERRA_SENTENCE_CORRECTION_METHODS,
        ),
    )
    exchanges = []
    recovery = {}
    failures = _correction_targets(source, slots, draft, correction_method, universal_extraction)
    if not failures and correction_method in (
        FIELD_TERRA_SENTENCE_CORRECTION_METHOD, PASSAGE_TERRA_SENTENCE_CORRECTION_METHOD,
    ):
        raise ValueError("SOURCE_BOUND_CORRECTION_PRIOR_DRAFT_INVALID")
    if failures:
        revise_intro = correction_method in TERRA_DRAFT_METHODS and (
            draft["introduction"] != previous["introduction"]
        )
        passage_choices = _correct_passages(
            source, slots, draft, failures, complete_json, exchanges,
            correction_method=correction_method, revise_introduction=revise_intro,
        )
        if model_call_budget == MAX_SENTENCE_CORRECTION_CALLS:
            failures = _correction_targets(source, slots, draft, correction_method, universal_extraction)
            if failures:
                recovery = _correct_sentences(
                    source, slots, draft, failures, complete_json, exchanges, recover=recover,
                    correction_method=correction_method, passage_choices=passage_choices,
                )
    document, error_code = _validate_sentence_draft(source, slots, draft, version)
    evidence = {
        "method": correction_method, "input_hash": digest_json(source),
        "guard_version": version, "prior_response_hash": digest_json(previous),
        "model_call_budget": model_call_budget, "exchanges": exchanges, "draft_hash": digest_json(draft),
    }
    if correction_method == FIELD_TERRA_SENTENCE_CORRECTION_METHOD:
        evidence["extraction_digest"] = digest_json(universal_extraction)
    if recover:
        evidence.update(method=SENTENCE_RECOVERY_METHOD, base_draft_hash=evidence["draft_hash"],
                        original_error_code=error_code)
        for index in _remaining_passage_errors(source, slots, draft):
            if options := recovery.get(index):
                _apply_variants(source, slots, draft, [index], [options])
        document, error_code = _validate_sentence_draft(source, slots, draft, version)
        evidence["draft_hash"] = digest_json(draft)
    return CorrectionResult(draft, document, error_code, evidence)


def recover_sentence_correction(source, previous, *, model_call_budget, attempts, preserve_notes=False,
                                correction_method=SENTENCE_CORRECTION_METHOD):
    """Replay the terminal draft and reframe proven wiring explanations without dispatch."""
    def recover(source, previous, **options):
        return _correct_sentence_draft(source, previous, recover=True, correction_method=correction_method, **options)

    return _replay_transcript(recover, source, previous, model_call_budget=model_call_budget, attempts=attempts,
                              preserve_notes=preserve_notes)


def recover_numbered_sentence_instructions(source, previous, *, model_call_budget, attempts, preserve_notes=False,
                                          correction_method=SENTENCE_CORRECTION_METHOD):
    """Finish recognized diagram instructions using the exact saved correction."""
    baseline = recover_sentence_correction(
        source, previous, model_call_budget=model_call_budget, attempts=attempts, preserve_notes=preserve_notes,
        correction_method=correction_method,
    )
    return _recover_sentence_passages(
        source, previous, baseline, preserve_notes=preserve_notes, errors=_COPY_REJECTIONS,
        equivalent=_instruction_equivalent, method=SENTENCE_INSTRUCTION_RECOVERY_METHOD,
        correction_method=correction_method,
    )


def _tool_installation_equivalent(statement):
    if (match := _TOOL_INSTALLATION.fullmatch(statement)) and all(
        _plain_label(match[label]) for label in ("tool", "target")
    ):
        tool, reference, target = match.group("tool", "reference", "target")
        return f"The {tool} {reference} must be fitted to the {target}."
    return None


def recover_tool_installation_sentence(source, previous, *, model_call_budget, attempts, preserve_notes=False,
                                       correction_method=SENTENCE_CORRECTION_METHOD):
    """Keep the authored tool, figure reference and installation target."""
    baseline = recover_numbered_sentence_instructions(
        source, previous, model_call_budget=model_call_budget, attempts=attempts, preserve_notes=preserve_notes,
        correction_method=correction_method,
    )
    return _recover_sentence_passages(
        source, previous, baseline, preserve_notes=preserve_notes,
        errors=_COPY_REJECTIONS | {"REWRITE_ACTION_MUTATION"},
        equivalent=_tool_installation_equivalent, method=SENTENCE_TOOL_RECOVERY_METHOD,
        correction_method=correction_method,
    )


def _service_procedure_equivalent(statement):
    if match := _COVER_REMOVAL.fullmatch(statement):
        return f'The bolts and pin-type retainer must be removed along with the {match["cover"]}.'
    if (match := _HARNESS_RETAINER_REMOVAL.fullmatch(statement)) and _plain_label(match["harness"]):
        return (
            f'First disconnect the pin-type retainers for the {match["harness"]}. '
            "Then remove both the fasteners and bracket."
        )
    if match := _ENGINE_SUPPORT.fullmatch(statement):
        feet, adapters, bar, bar_label, adapter_label = match.groups()
        if len({feet, adapters, bar}) == 3:
            return (
                f"Fit the feet from {feet} and the car bar adapters {adapters} onto the {bar} engine support bar. "
                f"Support the engine with the assembled bar. The special service tool to install is the {bar} {bar_label}. "
                f"For the suggested tool, install the {adapters} {adapter_label}. "
                "The illustrated adapter or a commercially available equivalent is acceptable. "
                f"For {feet} {bar_label}, use the illustrated tool or a commercially available equivalent."
            )
    if match := _CLEAN_SURFACE_REFERENCE.fullmatch(statement):
        return f'Confirm the mating surface is clean and clear of any foreign material. Follow the method in {match["reference"]}.'
    if (match := _INSTALLATION_REFERENCE.fullmatch(statement)) and (
        _plain_label(match["part"]) and match["part"].casefold() == match["title"].casefold()
    ):
        return f'The {match["part"]} must be fitted. Follow the steps in {match["reference"]} to fit it.'
    if match := _FINGER_TIGHT_OIL_PAN.fullmatch(statement):
        return f'{match["note"]} Limit bolt tightening to finger tight at this stage. Fit the oil pan together with its bolts.'
    return None


def recover_service_procedure_sentences(source, previous, *, model_call_budget, attempts, preserve_notes=False,
                                        correction_method=SENTENCE_CORRECTION_METHOD):
    """Recast held service steps with the same actions, tools and manual references."""
    baseline = recover_tool_installation_sentence(
        source, previous, model_call_budget=model_call_budget, attempts=attempts, preserve_notes=preserve_notes,
        correction_method=correction_method,
    )
    return _recover_sentence_passages(
        source, previous, baseline, preserve_notes=preserve_notes,
        errors=_COPY_REJECTIONS | {"REWRITE_ACTION_MUTATION", "REWRITE_DIRECTION_MUTATION"},
        equivalent=_service_procedure_equivalent, method=SENTENCE_SERVICE_PROCEDURE_RECOVERY_METHOD,
        correction_method=correction_method,
    )


def _recover_sentence_passages(source, previous, baseline, *, preserve_notes, errors, equivalent, method,
                               correction_method):
    if baseline.document is not None:
        return baseline

    version, slots, _ = _initial_draft(
        source, previous, preserve_notes=preserve_notes,
        allow_blank_rewrites=correction_method in TERRA_DRAFT_METHODS,
        retain_standalone_notes=preserve_notes and correction_method in (
            STANDALONE_NOTE_CORRECTION_METHOD, *TERRA_SENTENCE_CORRECTION_METHODS,
        ),
    )
    draft = baseline.response
    indices, proposals = [], []
    for index, error in _remaining_passage_errors(source, slots, draft).items():
        if error not in errors:
            continue
        original = slots[index]["text"].strip()
        wording = equivalent(original)
        if wording and wording in _statement_options(original, [wording]):
            indices.append(index)
            proposals.append([wording])
    if not proposals:
        return baseline
    _apply_variants(source, slots, draft, indices, proposals)
    document, error_code = _validate_sentence_draft(source, slots, draft, version)
    evidence = {**baseline.evidence, "method": method, "draft_hash": digest_json(draft)}
    return CorrectionResult(draft, document, error_code, evidence)
