"""Rebuild held Terra patches from verified replies and exact source instructions."""

from copy import deepcopy
from datetime import timezone
from hashlib import sha256
import re
from uuid import UUID

from . import article_lifecycle_store as store
from . import held_draft
from . import procedure_rewrite_auto as auto
from .article_document import project_ordered_document
from .article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE, HELD_PASSAGE_FORMAT, HELD_PATCH_PROFILE,
    HELD_REWRITE_PROFILE, RETAINED_HELD_PATCH_PROFILE as PROFILE, SOURCE_BOUND_CORRECTION_PROFILE,
    SOURCE_BOUND_REWRITE_PROFILE, digest_json,
)
from .authored_procedure_scope import (
    authored_replacement_title, require_authored_passage_scope, require_authored_procedure_scope,
)
from .held_draft import _select_patch, resolve_patch
from .held_rewrite import (
    _binding_marker, _binding_source, _key, _rejected_patch_binding, _verify_held_binding, _verify_rejected_state,
    _verify_wording_hold,
)
from .openai_terra import OPENAI_MODEL
from .procedure_normalize import normalize_captured_document
from .procedure_rewrite import resolve_rewrite_response, rewrite_prompt_context
from .procedure_rewrite_diagnostic_recovery import diagnostic_answer_labels, recast_unit_referral
from .procedure_rewrite_full import _get, _TOKENS
from .retained_compact_draft import select_compact_draft, verify_compact_parent
from .retained_note_label_repair import _Plan, _publish_archived_reply_repair, _source_evidence
from .retained_procedure_repair import _valid_audit
from .source_article_capture import _walk
from .source_job_persistence import (
    ACTIVE, RETAINED_NOTICE_REPROJECTION, _cursor, source_bound_correction_prior_attempt, transform_owner_matches,
)
from . import universal_validation
from .workshop_quality import WORDING_LOW, require_workshop_revision, wording_correction_paths


METHOD = "retained-held-patch-scope-v1"
CHECKPOINT = "held_patch_recovery"
_INVALID = "HELD_PATCH_RECOVERY_INVALID"
_STALE = "HELD_PATCH_RECOVERY_STALE"
_CLAUSE = "REWRITE_CLAUSE_MUTATION"
_UNCHANGED = "REWRITE_UNCHANGED"
_DIRECTION = "REWRITE_DIRECTION_MUTATION"
_TECHNICAL = "REWRITE_TECHNICAL_MUTATION"
_TERMINAL = re.compile(r"\bterminal[ \t]+\Z", re.I)
_ROLLOUT_ERRORS = frozenset({_UNCHANGED, _DIRECTION})
_TERMINAL_ERRORS = frozenset({_TECHNICAL, _UNCHANGED, "REWRITE_PROSE_TOO_SIMILAR"})
_BOUND_ERRORS = frozenset({_UNCHANGED, "REWRITE_PROSE_TOO_SIMILAR"})
_BOUND_PASSAGE_ERRORS = _BOUND_ERRORS | {"REWRITE_ACTION_MUTATION", _TECHNICAL}
_BOUND_LABEL_GUARDS = {
    auto.ASSEMBLY_LABEL_GUARD: ("retained_assembly_paths", "Preserve the authored shaft and component labels."),
    auto.DIAGNOSTIC_LABEL_GUARD: ("retained_diagnostic_paths", "Preserve the scan tool labels and rights notices."),
}
_SLOT_MISMATCH = "REWRITE_SLOT_MISMATCH"
_LIST_PASSAGE_ERRORS = frozenset({_DIRECTION, "REWRITE_ACTION_MUTATION", "REWRITE_PROSE_TOO_SIMILAR"})


def _lost_scope(source_text, text):
    try:
        require_authored_passage_scope(source_text, text)
    except ValueError as error:
        if str(error) == _CLAUSE:
            return True
        raise
    return False


def _reselect(source, raw, patch):
    """Only restore the exact prior row where all three alternatives lost scope."""
    old = resolve_patch(source, raw, patch)
    reply = resolve_patch(source, raw, patch, publication_scope=True)
    choices = dict(zip(patch["targets"], raw["rewrites"], strict=True))
    paths = []
    for previous, rejected, selected in zip(
        patch["draft"]["replacements"], old["replacements"], reply["replacements"], strict=True,
    ):
        if selected == rejected:
            continue
        path = selected["path"]
        original = _get(source, path)
        if (path not in choices or selected != previous or selected["action"] != "rewrite"
                or not _lost_scope(original, rejected["text"])
                or not all(_lost_scope(original, text) for text in choices[path]["candidates"])):
            raise ValueError(_INVALID)
        paths.append(path)
    if not paths:
        raise ValueError(_INVALID)
    return reply, paths


def _verify_unchanged(source, raw, profile, context):
    try:
        resolve_rewrite_response(source, raw, profile, context)
    except ValueError as error:
        if str(error) != _UNCHANGED:
            raise ValueError(_INVALID) from error
    else:
        raise ValueError(_INVALID)


def _failed_selection(source, raw, profile, context, *, prompt_version):
    """Replay an unscoped patch or a rejected-only edit with the archived selector."""
    if profile == HELD_PATCH_PROFILE:
        if prompt_version != auto._NOTE_LABEL_PROMPT_VERSION or set(context) != {"draft", "targets"}:
            raise ValueError(_INVALID)
        patch = context
    elif profile == HELD_EDIT_PROFILE:
        if (prompt_version != auto._PROSE_PROMPT_VERSION or not context.get("publication_scope")
                or not context.get("pooled") or not context.get("rejection_codes")):
            raise ValueError(_INVALID)
        patch = context["patch"]
    else:
        raise ValueError(_INVALID)

    _verify_unchanged(source, raw, profile, context)
    if profile == HELD_EDIT_PROFILE:
        codes = context["rejection_codes"]
        placeholders = {
            row["path"] for row in patch["draft"]["replacements"]
            if row["action"] == "rewrite" and row["text"] == _get(source, row["path"])
        }
        if (placeholders != codes.keys() or placeholders != set(patch["targets"])
                or any(_UNCHANGED not in errors for errors in codes.values())):
            raise ValueError(_INVALID)
    draft, rejected = _select_patch(
        source, raw, patch, published_labels=None, localize=True,
        publication_scope=context.get("publication_scope", False), pooled=context.get("pooled", False),
    )
    failures = auto.failed_rewrite_passages(source, draft, prompt_version=prompt_version)
    if (not rejected or not rejected.issubset(patch["targets"]) or rejected & auto.model_legend_paths(source)
            or {row["path"]: row["code"] for row in failures} != dict.fromkeys(rejected, _UNCHANGED)):
        raise ValueError(_INVALID)
    for before, after in zip(patch["draft"]["replacements"], draft["replacements"], strict=True):
        if after["path"] in rejected and after != before:
            raise ValueError(_INVALID)
    return draft, rejected


def _recover_model_legend(source, raw, context):
    """Retain only the complete source legend rejected by both saved rounds."""
    if not context.get("pooled") or not context.get("publication_scope"):
        raise ValueError(_INVALID)
    _verify_unchanged(source, raw, HELD_EDIT_PROFILE, context)
    patch = context["patch"]
    reply, rejected = _select_patch(
        source, raw, patch, published_labels=None, publication_scope=True, pooled=True, localize=True,
    )
    codes = context.get("rejection_codes", {})
    if (not rejected or rejected != auto.model_legend_paths(source)
            or any(_UNCHANGED not in codes.get(path, ()) for path in rejected)):
        raise ValueError(_INVALID)
    paths = []
    for prior, row in zip(patch["draft"]["replacements"], reply["replacements"], strict=True):
        path = row["path"]
        if path in rejected:
            if row != prior or row["action"] != "rewrite" or row["text"] != _get(source, path):
                raise ValueError(_INVALID)
            row.update(action="retain", reason="Keep the vehicle model paired with its illustration number.")
            paths.append(path)
    return reply, paths


def _recover_compact_sides(source, raw, context):
    """Reproduce the v2 failure before trying any of its saved alternatives."""
    patch = context["patch"]
    _verify_unchanged(source, raw, HELD_PATCH_PROFILE, context)
    with auto.legacy_direction_spelling():
        _, rejected = _select_patch(
            source, raw, patch, published_labels=None, publication_scope=True, localize=True,
        )
    paths = [path for path in patch["targets"] if path in rejected]
    if (not paths or set(paths) != rejected
            or not all(auto._COMPACT_SIDE.search(_get(source, path)) for path in paths)):
        raise ValueError(_INVALID)
    # Selection now uses the corrected grammar. Every passage, including the
    # old placeholders, must pass before the full document can be rendered.
    try:
        reply = resolve_patch(source, raw, patch, publication_scope=True)
    except ValueError as error:
        raise ValueError(_INVALID) from error
    return reply, paths


_FASTENER_STEP = re.compile(
    r"(?P<component>Steering Knuckle|Ball Joint|Tie Rod End|Stabilizer Link) "
    r"(?P<fastener>Nut|Bolt) *(?P<number>\(\d+\)) *» *(?P<action>Remove|Install and Tighten)\.?", re.I,
)
_ARM_POSITION = re.compile(
    r"Position the (?P<end>front|rear) (?P<level>lower|upper) control arm *"
    r"(?P<number>\(\d+\)) on the vehicle\.", re.I,
)


def _numbered_step(original):
    """Preserve the callout's owner and the full operation, including tightening."""
    if match := _FASTENER_STEP.fullmatch(original):
        part = f"{match['fastener'].lower()} {match['number']} for this {match['component'].lower()}"
        if match["action"].lower() == "remove":
            return f"Remove {part}."
        return f"Install {part} and tighten it."
    if match := _ARM_POSITION.fullmatch(original):
        arm = f"{match['level'].lower()} {match['end'].lower()} control arm"
        return f"Place the {arm} {match['number']} in position on your vehicle."
    return None


def _recast_held_steps(source, raw, context):
    reply = resolve_rewrite_response(source, raw, HELD_FEEDBACK_PROFILE, context)
    repeated = wording_correction_paths(source, reply["replacements"])
    # Replay prior numbered-step repairs exactly before considering a diagnostic repair.
    for recast in (_numbered_step, recast_unit_referral):
        changes = {}
        for row in reply["replacements"]:
            path = row["path"]
            if row["action"] != "rewrite" or path not in repeated:
                continue
            replacement = recast(_get(source, path))
            if replacement and replacement != row["text"]:
                changes[path] = replacement
        if not changes:
            continue
        if recast is recast_unit_referral:
            changes.update(diagnostic_answer_labels(source))
        paths = []
        for row in reply["replacements"]:
            path = row["path"]
            if path in changes and row["action"] == "rewrite" and row["text"] != changes[path]:
                row["text"] = changes[path]
                paths.append(path)
        return reply, paths
    raise ValueError(_INVALID)


def _repair_held_wording(cur, prior, candidate, attempt, context, wording_edits):
    """Bind each edit to the exact selected passage, including any failed source placeholders."""
    source = prior["checkpoint"]["normalized_document"]
    rejected = set()
    if prior["error_code"] == _UNCHANGED:
        binding = _rejected_patch_binding(cur, prior, candidate, attempt)
        draft = binding["patch"]["draft"]
        rejected = set(binding["rejected_paths"])
        if any(_UNCHANGED not in context["feedback"].get(path, ()) for path in rejected):
            raise ValueError(_INVALID)
    else:
        draft = resolve_rewrite_response(source, attempt["response"], prior["rewrite_profile_version"], context)

    return _apply_wording_edits(
        source, draft, wording_edits, rejected=rejected, invalid=_INVALID,
        universal_extraction=prior["checkpoint"].get("universal_extraction"),
    )


def _apply_wording_edits(source, draft, wording_edits, *, invalid, rejected=frozenset(), retained_labels=None,
                         preserve_reasons=False, successor_guard=None, universal_extraction=None):
    """Apply only source-bound changes on editable overlaps and required placeholders."""
    if not isinstance(wording_edits, dict) or not wording_edits or not rejected <= wording_edits.keys():
        raise ValueError(invalid)
    plan = held_draft._plan(source, retained_labels, draft=draft)
    if successor_guard is not None:
        # Preserve the original prompt, full draft and historical score. Only
        # the successor plan may retain these source-derived labels.
        if (retained_labels is not None or plan["prompt_version"] != auto._PROSE_PROMPT_VERSION
                or successor_guard not in (auto.BULLETIN_INDEX_GUARD, *_BOUND_LABEL_GUARDS)):
            raise ValueError(invalid)
        paths = auto._V55_RETENTION_GUARDS[successor_guard](source)
        retained_labels = {path: [_get(source, path)] for path in paths}
        if not paths or not retained_labels.keys() <= {s["path"] for s in plan["slots"] if held_draft._editable(s)}:
            raise ValueError(invalid)
        plan["prompt_version"] = successor_guard
        for slot in plan["slots"]:
            if slot["path"] in retained_labels:
                slot["required_action"] = "retain"
    paths = [slot["path"] for slot in plan["slots"] if held_draft._editable(slot) and slot["path"] in wording_edits]
    if set(paths) != wording_edits.keys():
        raise ValueError(invalid)
    saved = draft["replacements"]
    if preserve_reasons:
        # The full v1 reply records free-form reasons. Selection uses the ordinal row format.
        draft = {**draft, "replacements": [
            held_draft._row(slot, row["text"]) for slot, row in zip(plan["slots"], saved, strict=True)
        ]}
    selected = held_draft._patch_rows(plan, {"draft": draft, "targets": paths})
    for path in paths:
        original = _get(source, path)
        edit = wording_edits[path]
        if (not isinstance(edit, dict) or set(edit) != {"source_sha256", "prior_sha256", "text"}
                or not isinstance(edit["text"], str) or edit["text"] in (original, selected[path])
                or sha256(original.encode()).hexdigest() != edit["source_sha256"]
                or sha256(selected[path].encode()).hexdigest() != edit["prior_sha256"]):
            raise ValueError(invalid)
        selected[path] = edit["text"]

    # Only reopen accepted passages if the actual placeholder repairs still leave a wording hold.
    additional = wording_edits.keys() - rejected
    if additional:
        fixed = [
            {**row, "text": selected[row["path"]]} if row["path"] in rejected else row
            for row in draft["replacements"]
        ]
        if universal_extraction is None:
            eligible = wording_correction_paths(source, fixed, retained_labels=retained_labels)
        else:
            eligible = universal_validation.field_correction_paths(
                source, fixed, universal_extraction=universal_extraction, introduction=draft["introduction"],
            )
        if not additional <= eligible:
            raise ValueError(invalid)

    # One exact column goes through the same checks as the archived alternatives.
    reply, _ = held_draft._select(
        source, plan, draft["introduction"], {path: [text] for path, text in selected.items()},
        publication_scope=True, pooled=True,
    )
    for previous, row in zip(saved, reply["replacements"], strict=True):
        if preserve_reasons:
            row["reason"] = previous["reason"]
        if row != {**previous, "text": selected.get(previous["path"], previous["text"])}:
            raise ValueError(invalid)
    return reply, paths


def _verify_failure(cur, prior, candidate, attempt):
    checkpoint = prior["checkpoint"]
    revision = candidate["canonical_article_revision_id"]
    if (any(candidate[field] != prior[field] for field in (
                "canonical_article_id", "source_revision_id", "transformation_key",
                "normalization_version", "rewrite_profile_version",
            ))
            or candidate["review_status"] != "UNREVIEWED" or store._latest_content_review(cur, candidate)
            or checkpoint.get("candidate_revision_id") != str(revision)
            or checkpoint.get("normalized_document") != candidate["normalized_source_document"]
            or checkpoint.get("normalized_hash") != candidate["normalized_source_hash"]
            or candidate["normalized_source_hash"] != digest_json(candidate["normalized_source_document"])
            or attempt["input_hash"] != candidate["normalized_source_hash"]
            or not isinstance(attempt["response"], dict) or attempt["response_hash"] != digest_json(attempt["response"])
            or attempt["prompt_hash"] != candidate["model_metadata"].get("prompt_hash")
            or candidate["model_metadata"].get("profile_version") != prior["rewrite_profile_version"]
            or not store._matches_rewrite_model(attempt, candidate["model_metadata"])
            or candidate["rewrite_result_hash"] != digest_json(candidate["canonical_document"])
            or candidate["validation_hash"] != digest_json(candidate["validation_report"])
            or candidate["model_metadata"].get("transformation_method") is not None
            or attempt["source_fetch_job_id"] != prior["source_fetch_job_id"]
            or attempt["profile_version"] != prior["rewrite_profile_version"]
            or attempt["canonical_article_revision_id"] != revision or attempt["attempt_number"] != 1
            or not 1 <= attempt["lease_token"] <= prior["lease_token"]
            or attempt["model"] != OPENAI_MODEL or attempt["provider"] != "openai"
            or attempt["dispatched_at"] is None or attempt["completed_at"] is None
            or attempt["completed_at"] < attempt["dispatched_at"]):
        raise ValueError(_INVALID)
    source = candidate["normalized_source_document"]
    document = candidate["canonical_document"]
    if project_ordered_document(document) != {
        "body": candidate["canonical_body"], "steps": candidate["canonical_steps"], "images": candidate["canonical_images"],
    }:
        raise ValueError(_INVALID)
    if prior["error_code"] == WORDING_LOW:
        if attempt["status"] != "succeeded" or attempt["error_code"] is not None:
            raise ValueError(_INVALID)
        _verify_wording_hold(cur, prior, candidate)
        return
    profile, code = prior["rewrite_profile_version"], prior["error_code"]
    if (code == _UNCHANGED or (code == _DIRECTION and profile in (AUTOMATIC_REWRITE_PROFILE, HELD_REWRITE_PROFILE))
            or (code in (_SLOT_MISMATCH, _TECHNICAL) and profile == AUTOMATIC_REWRITE_PROFILE)
            or (profile == SOURCE_BOUND_REWRITE_PROFILE and code in _BOUND_ERRORS)):
        try:
            _verify_rejected_state(prior, candidate, attempt)
        except ValueError as error:
            raise ValueError(_INVALID) from error
        return
    if (candidate["status"] != "validated" or candidate["published_at"] is not None
            or checkpoint.get("validation_hash") != candidate["validation_hash"]
            or checkpoint.get("rewrite_error_code") or checkpoint.get("workshop_quality") is not None
            or attempt["status"] != "succeeded" or attempt["error_code"] is not None):
        raise ValueError(_INVALID)
    validation = store.automatic_candidate_validation(cur, prior, candidate, require_current=True)
    if not validation.passed or validation.report != candidate["validation_report"]:
        raise ValueError(_INVALID)
    try:
        require_authored_procedure_scope(source, document, rewritten_paths=validation.report["changed_prose_slots"])
    except ValueError as error:
        if str(error) == _CLAUSE:
            return
    raise ValueError(_INVALID)


def _rollout_source(cur, article, prior):
    """Prove the original admission and the resumed model claim on the same observation."""
    from .new_article_worker import WorkerBlocked, _timestamp, _uuid

    checkpoint = prior["checkpoint"]
    rollout = checkpoint.get("new_article_rollout")
    if (prior["rewrite_profile_version"] != AUTOMATIC_REWRITE_PROFILE
            or prior["request_generation"] != 0 or prior["max_attempts"] != 1 or prior["lease_token"] != 2
            or prior["lease_expires_at"] is not None or prior["heartbeat_at"] is not None
            or any(key in checkpoint for key in (
                "source_bound_rewrite", "awaiting_model_configuration", RETAINED_NOTICE_REPROJECTION,
                "source_only_reprojection", "bankone_exact_recovery", "content_review",
            ))
            or not isinstance(rollout, dict)
            or set(rollout) != {"rollout_id", "cutoff", "source_sha", "max_model_attempts"}
            or type(rollout["max_model_attempts"]) is not int or rollout["max_model_attempts"] != 1
            or not isinstance(rollout["source_sha"], str) or not re.fullmatch("[a-f0-9]{40}", rollout["source_sha"])):
        raise ValueError(_INVALID)
    try:
        _uuid(rollout["rollout_id"])
        _uuid(checkpoint.get("rollout_model_observation_id"))
        cutoff = _timestamp(rollout["cutoff"])
    except WorkerBlocked as error:
        raise ValueError(_INVALID) from error
    if prior["created_at"] <= cutoff:
        raise ValueError(_INVALID)
    # The editor can bind a rejected automatic reply. Ordinary held scheduling
    # checks successful automatic predecessors separately.
    source = _binding_source(cur, article, prior, HELD_REWRITE_PROFILE)
    if str(source["source_observation_id"]) != checkpoint["rollout_model_observation_id"]:
        raise ValueError(_INVALID)
    return source


def _rollout_binding(cur, article, prior, *, lock):
    source = _rollout_source(cur, article, prior)
    candidate, attempt = _verified_candidate(cur, prior, lock=lock)
    return _binding_marker(prior, source, [attempt], candidate), candidate, attempt


def _verify_rollout_rejection(source, raw, *, prompt_version, error_code, profile_version=AUTOMATIC_REWRITE_PROFILE):
    """Reproduce the archived rejection before making any change to the draft."""
    try:
        auto.render_auto(source, raw, prompt_version=prompt_version, profile_version=profile_version)
    except ValueError as error:
        if str(error) != error_code:
            raise ValueError(_INVALID) from error
    else:
        raise ValueError(_INVALID)


def _terminal_prepositions_only(original, proposed):
    """Identify a rejected draft for editing using the original token spans."""
    before = list(_TOKENS.finditer(original))
    after = list(_TOKENS.finditer(proposed))
    if len(before) != len(after):
        return False
    changed = False
    for old, new in zip(before, after, strict=True):
        number = old.group()
        if number == new.group():
            continue
        if (not re.fullmatch(r"[0-9]+", number)
                or new.group() not in (number + " of", number + " at", number + " to")
                or not _TERMINAL.search(original, 0, old.start())
                or not _TERMINAL.search(proposed, 0, new.start())):
            return False
        changed = True
    return changed


def _failed_rollout_paths(source, raw, *, prompt_version, error_code):
    _verify_rollout_rejection(source, raw, prompt_version=prompt_version, error_code=error_code)
    # Rendering checks row structure before prose. A later unchanged row can
    # fail first even when an earlier row also mutates a direction.
    failures = auto.failed_rewrite_passages(source, raw, prompt_version=prompt_version)
    codes = {failure["code"] for failure in failures}
    if error_code not in codes:
        raise ValueError(_INVALID)
    if error_code == _TECHNICAL:
        # The raw v55 grammar absorbed a preposition after a terminal number.
        # Every affected row still needs an edit that passes the original grammar.
        if prompt_version != auto._PROSE_PROMPT_VERSION or not codes <= _TERMINAL_ERRORS:
            raise ValueError(_INVALID)
        texts = {row["path"]: row["text"] for row in raw["replacements"]}
        for failure in failures:
            path = failure["path"]
            if failure["code"] == _TECHNICAL and not _terminal_prepositions_only(_get(source, path), texts[path]):
                raise ValueError(_INVALID)
    elif not codes <= _ROLLOUT_ERRORS:
        raise ValueError(_INVALID)
    return {failure["path"] for failure in failures}


def _unique_list_id(source, received, expected):
    """Require a unique omission of four hex digits and one separator inside a block UUID."""
    matches = []
    for node in _walk(source["blocks"]):
        identifier = node.get("block_id")
        if identifier == received:
            return False
        if not isinstance(identifier, str) or not re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:block:[0-9]{4}", identifier,
        ):
            continue
        # A truncated response can join two adjacent groups. Keep the first
        # and last groups intact. Count a missing whole group just once by
        # assigning the separator to its end, never its beginning.
        for start in range(9, 20):
            if identifier[start] != "-" and identifier[:start] + identifier[start + 5:] == received:
                matches.append(identifier)
    return matches == [expected]


def _restore_rollout_list_id(source, raw, *, prompt_version):
    """Restore a single truncated middle item ID only between two intact editable siblings."""
    if prompt_version != auto._NOTE_LABEL_PROMPT_VERSION:
        raise ValueError(_INVALID)
    _verify_rollout_rejection(source, raw, prompt_version=prompt_version, error_code=_SLOT_MISMATCH)
    slots = held_draft._plan(source, draft=raw)["slots"]
    rows = raw["replacements"]
    if len(rows) != len(slots):
        raise ValueError(_INVALID)
    damaged = []
    for index, (slot, row) in enumerate(zip(slots, rows, strict=True)):
        if (not isinstance(row, dict) or set(row) != {"block_id", "path", "action", "text", "reason"}
                or not all(isinstance(value, str) for value in row.values()) or not row["text"].strip()
                or row["path"] != slot["path"] or row["action"] != slot["required_action"]):
            raise ValueError(_INVALID)
        if row["block_id"] != slot["block_id"]:
            damaged.append(index)
    if len(damaged) != 1:
        raise ValueError(_INVALID)
    [index] = damaged
    path = slots[index]["path"]
    if not re.fullmatch(r"/blocks/[0-9]+/items/1", path):
        raise ValueError(_INVALID)
    parent = _get(source, path.removesuffix("/items/1"))
    expected = parent["block_id"]
    received = rows[index]["block_id"]
    siblings = slots[index - 1:index + 2]
    if (parent["type"] != "unordered_list" or len(parent["items"]) != 3
            or not all(isinstance(item, str) for item in parent["items"])
            or len(siblings) != 3 or any(slot["block_id"] != expected or not held_draft._editable(slot) for slot in siblings)
            or not _unique_list_id(source, received, expected)):
        raise ValueError(_INVALID)

    draft = deepcopy(raw)
    draft["replacements"][index]["block_id"] = expected
    if auto._restore_authored_note_labels(source, draft) != draft:
        raise ValueError(_INVALID)
    failures = auto.failed_rewrite_passages(source, draft, prompt_version=prompt_version)
    if not failures or any(failure["code"] not in _LIST_PASSAGE_ERRORS for failure in failures):
        raise ValueError(_INVALID)
    # Even a valid sentence under the damaged ID needs a source- and prior-hashed manual edit.
    rejected = {failure["path"] for failure in failures} | {path}
    evidence = {
        "path": path, "received_block_id": received, "source_block_id": expected,
        "original_response_hash": digest_json(raw), "aligned_response_hash": digest_json(draft),
        "passage_failures": failures,
    }
    return draft, rejected, evidence


def _rollout_scope_paths(source, draft, rejected):
    """Locate additional authored-scope failures on historically accepted rewrites."""
    return {
        row["path"] for row in draft["replacements"]
        if row["action"] == "rewrite" and row["path"] not in rejected
        and _lost_scope(_get(source, row["path"]), row["text"])
    }


def _archived_metadata(attempt, version):
    metadata = {key: attempt[key] for key in ("provider", "model", "profile_version", "prompt_hash")}
    if auto._keeps_authored_note_labels(version):
        metadata["prompt_version"] = version
    return metadata


def _single_attempt(cur, prior, *, lock):
    suffix = " FOR UPDATE" if lock else ""
    rounds = cur.execute("SELECT * FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s" + suffix,
                         (prior["source_fetch_job_id"],)).fetchall()
    if len(rounds) != 1:
        raise ValueError(_INVALID)
    return rounds[0]


def _verified_candidate(cur, prior, *, lock):
    suffix = " FOR UPDATE" if lock else ""
    candidate = cur.execute("SELECT * FROM canonical_article_revisions WHERE transformation_key=%s" + suffix,
                            (prior["transformation_key"],)).fetchone()
    if not candidate:
        raise ValueError(_INVALID)
    attempt = _single_attempt(cur, prior, lock=lock)
    _verify_failure(cur, prior, candidate, attempt)
    return candidate, attempt


def _rollout_evidence(prior, marker, captured, candidate, attempt, version):
    metadata = _archived_metadata(attempt, version)
    if (captured["source_fetch_job_id"] != prior["source_fetch_job_id"]
            or captured["request_generation"] != prior["request_generation"]
            or attempt["lease_token"] != prior["lease_token"] or candidate["model_metadata"] != metadata
            or not prior["created_at"] <= captured["captured_at"] <= attempt["dispatched_at"]):
        raise ValueError(_INVALID)
    return {
        "binding_hash": digest_json(marker), "model_metadata_hash": digest_json(metadata),
        "vehicle_hash": digest_json(captured["captured_context"]["vehicle"]),
        "lease_token": attempt["lease_token"], "request_generation": prior["request_generation"],
        "dispatched_at": attempt["dispatched_at"].astimezone(timezone.utc).isoformat(),
        "completed_at": attempt["completed_at"].astimezone(timezone.utc).isoformat(),
    }


def _restore_bulletin_metadata(cur, prior, source, replay, failures, paths):
    """Bind the same rejected, comma-delimited index in the original reply and the terminal draft."""
    from .procedure_rewrite_sentence_correction import TERRA_SENTENCE_CORRECTION_METHOD

    keywords = paths[1]
    if (replay.evidence["method"] != TERRA_SENTENCE_CORRECTION_METHOD
            or failures != [{"path": keywords, "code": _UNCHANGED}]):
        raise ValueError(_INVALID)
    _, attempt = store._bound_correction_draft(cur, prior, source)
    previous = attempt["response"]
    if (digest_json(previous) != replay.evidence["prior_response_hash"]
            or auto.failed_rewrite_passages(source, previous, prompt_version=attempt["guard_version"]) != failures):
        raise ValueError(_INVALID)
    delimited = ", ".join(_get(source, keywords).split(" "))
    for draft in (previous, replay.response):
        rows = {row["path"]: row for row in draft["replacements"]}
        if (any(rows[path]["action"] != "rewrite" for path in paths)
                or rows[keywords]["text"] != delimited):
            raise ValueError(_INVALID)
    return _restore_source_rows(
        source, replay.response, paths, "Preserve the bulletin search index and rights notice verbatim.",
    )


def _restore_source_rows(source, draft, paths, reason):
    restored = deepcopy(draft)
    for row in restored["replacements"]:
        if row["path"] in paths:
            if row["action"] != "rewrite":
                raise ValueError(_INVALID)
            row.update(action="retain", text=_get(source, row["path"]), reason=reason)
    return restored


def _delivery_receipt(job, attempt):
    return {
        "request_generation": job["request_generation"], "lease_token": attempt["lease_token"],
        "provider": attempt["provider"], "model": attempt["model"],
        "status": attempt["status"], "error_code": attempt["error_code"],
        "job_created_at": job["created_at"].astimezone(timezone.utc).isoformat(),
        "prepared_at": attempt["created_at"].astimezone(timezone.utc).isoformat(),
        "dispatched_at": attempt["dispatched_at"].astimezone(timezone.utc).isoformat(),
        "completed_at": attempt["completed_at"].astimezone(timezone.utc).isoformat(),
    }


def _original_transport_failure(cur, article, prior, captured, *, lock):
    """The rollout owns the capture. Its ambiguous dispatch must never supply a draft."""
    original = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                           (captured["source_fetch_job_id"],)).fetchone()
    checkpoint = prior["checkpoint"]
    marker = checkpoint["source_bound_rewrite"]
    if (not original or original["source_fetch_job_id"] != captured["source_fetch_job_id"]
            or original["source_fetch_job_id"] == prior["source_fetch_job_id"]
            or str(original["source_fetch_job_id"]) != marker["prior_job_id"]
            or original["status"] != "dead_letter" or original["phase"] != "rewriting"
            or original["error_code"] != "MODEL_TRANSPORT_FAILED" or original["retry_count"] != 1
            or set(original["checkpoint"]) - {"universal_extraction"} != {
                "normalized_document", "normalized_hash", "new_article_rollout", "rollout_model_observation_id",
            }
            or ("universal_extraction" in original["checkpoint"]
                and original["checkpoint"]["universal_extraction"] != checkpoint.get("universal_extraction"))
            or original["checkpoint"]["normalized_document"] != checkpoint["normalized_document"]
            or original["checkpoint"]["normalized_hash"] != checkpoint["normalized_hash"]
            or cur.execute("SELECT 1 FROM canonical_article_revisions WHERE transformation_key=%s",
                           (original["transformation_key"],)).fetchone()):
        raise ValueError(_INVALID)
    source = _rollout_source(cur, article, original)
    if (source != _binding_source(cur, article, prior, HELD_REWRITE_PROFILE)
            or any(source[field] != captured[field] for field in (
                "source_observation_id", "source_fetch_job_id", "request_generation",
                "source_fingerprint", "projection_version",
            )) or captured["request_generation"] != original["request_generation"]):
        raise ValueError(_INVALID)
    attempt = _single_attempt(cur, original, lock=lock)
    vehicle = captured["captured_context"].get("vehicle")
    if (attempt["source_fetch_job_id"] != original["source_fetch_job_id"]
            or attempt["attempt_number"] != 1 or attempt["lease_token"] != original["lease_token"]
            or attempt["profile_version"] != AUTOMATIC_REWRITE_PROFILE
            or attempt["provider"] != "inception" or attempt["model"] != "mercury-3"
            or attempt["status"] != "ambiguous" or attempt["error_code"] != "MODEL_DELIVERY_AMBIGUOUS"
            or any(attempt[key] is not None for key in ("response", "response_hash", "canonical_article_revision_id"))
            or attempt["input_hash"] != checkpoint["normalized_hash"]
            or attempt["dispatched_at"] is None or attempt["completed_at"] is None
            or not original["created_at"] <= captured["captured_at"] <= attempt["created_at"]
            <= attempt["dispatched_at"] <= attempt["completed_at"] <= prior["created_at"]
            or not isinstance(vehicle, dict)):
        raise ValueError(_INVALID)
    version = auto._auto_prompt_version(
        checkpoint["normalized_document"], context=vehicle, profile_version=AUTOMATIC_REWRITE_PROFILE,
        prompt_hash=attempt["prompt_hash"],
    )
    if version != auto._PROSE_PROMPT_VERSION:
        raise ValueError(_INVALID)
    return {
        "job_id": marker["prior_job_id"], "checkpoint_hash": digest_json(original["checkpoint"]),
        "captured_at": captured["captured_at"].astimezone(timezone.utc).isoformat(),
        "vehicle_hash": digest_json(vehicle), "guard_version": version,
        "attempt": store._correction_round_bindings([attempt])[0], **_delivery_receipt(original, attempt),
    }


def _repair_bound_draft(cur, article, prior, *, lock, wording_edits):
    """Reopen one failed source-bound Terra reply after a rollout returned no content."""
    checkpoint = prior["checkpoint"]
    marker = checkpoint.get("source_bound_rewrite")
    if (not wording_edits or prior["request_generation"] != 1 or prior["max_attempts"] != 1
            or prior["lease_token"] != 1 or prior["lease_expires_at"] is not None or prior["heartbeat_at"] is not None
            or prior["status"] != "dead_letter" or prior["phase"] != "validating"
            or prior["error_code"] not in _BOUND_ERRORS or set(checkpoint) - {"universal_extraction"} != {
                "normalized_document", "normalized_hash", "source_bound_rewrite", "rewrite_error_code",
                "candidate_revision_id",
            }
            or not isinstance(marker, dict) or set(marker) != {
                "actor", "reason", "version", "prior_job_id", "prior_generation", "source_revision_id",
            }
            or not _valid_audit(marker["actor"], marker["reason"])
            or type(marker["version"]) is not int or marker["version"] != 1
            or type(marker["prior_generation"]) is not int or marker["prior_generation"] != 0
            or marker["source_revision_id"] != str(prior["source_revision_id"])):
        raise ValueError(_INVALID)
    candidate, attempt = _verified_candidate(cur, prior, lock=lock)
    captured = _source_evidence(
        cur, article, prior["source_revision_id"], article["descriptor_source_snapshot_id"], lock=lock,
    )
    source = candidate["normalized_source_document"]
    version = auto._PROSE_PROMPT_VERSION
    try:
        original = _original_transport_failure(cur, article, prior, captured, lock=lock)
        archived = source_bound_correction_prior_attempt(cur, prior)
    except ValueError as error:
        raise ValueError(_INVALID) from error
    if (normalize_captured_document(captured) != source or archived != {**attempt, "guard_version": version}
            or not prior["created_at"] <= attempt["created_at"] <= attempt["dispatched_at"]):
        raise ValueError(_INVALID)

    draft = attempt["response"]
    _verify_rollout_rejection(source, draft, profile_version=SOURCE_BOUND_REWRITE_PROFILE,
                              prompt_version=version, error_code=prior["error_code"])
    failures = auto.failed_rewrite_passages(source, draft, prompt_version=version)
    codes = {failure["code"] for failure in failures}
    metadata = {**_archived_metadata(attempt, version), "passage_errors": failures}
    if (prior["error_code"] not in codes or not codes <= _BOUND_PASSAGE_ERRORS
            or candidate["model_metadata"] != metadata):
        raise ValueError(_INVALID)
    rejected = {failure["path"] for failure in failures}
    # A retained group must come from the source and explain at least one
    # rejected label. A mixed document cannot choose between two guards.
    retained = []
    for guard, (_, reason) in _BOUND_LABEL_GUARDS.items():
        paths = auto._V55_RETENTION_GUARDS[guard](source)
        if not rejected.intersection(paths):
            continue
        if retained or any(f["code"] not in _BOUND_ERRORS for f in failures if f["path"] in paths):
            raise ValueError(_INVALID)
        draft = _restore_source_rows(source, draft, paths, reason)
        retained = paths
        version = guard

    scope_rejected = _rollout_scope_paths(source, draft, rejected)
    reply, paths = _apply_wording_edits(
        source, draft, wording_edits, rejected=rejected.difference(retained) | scope_rejected, invalid=_INVALID,
        preserve_reasons=True, successor_guard=version if retained else None,
        universal_extraction=checkpoint.get("universal_extraction"),
    )
    details = {
        "source_bound_rewrite": {
            "original": original, "model_metadata_hash": digest_json(metadata), **_delivery_receipt(prior, attempt),
        },
        "prior_draft_hash": digest_json(attempt["response"]), "rejected_paths": sorted(rejected),
        "wording_edits": wording_edits,
    }
    if retained:
        evidence_key, _ = _BOUND_LABEL_GUARDS[version]
        details["prior_guard_version"] = auto._PROSE_PROMPT_VERSION
        details[evidence_key] = retained
        paths = [row["path"] for row in reply["replacements"]
                 if row["path"] in wording_edits or row["path"] in retained]
    if scope_rejected:
        details["scope_rejected_paths"] = sorted(scope_rejected)
    return _candidate_repair_plan(article, prior, captured, candidate, attempt, reply, paths, version, details)


def _repair_sentence_draft(cur, article, prior, *, lock, wording_edits):
    """Reopen the exact terminal response when both correction rounds predate a candidate."""
    from .held_rewrite import _binding_evidence

    checkpoint = prior["checkpoint"]
    allowed = {_UNCHANGED, "REWRITE_PROSE_TOO_SIMILAR"}
    if (prior["status"] != "dead_letter" or prior["phase"] != "rewriting" or prior["error_code"] not in allowed
            or prior["max_attempts"] != 1 or prior["lease_token"] != 1 or prior["lease_expires_at"] is not None
            or prior["heartbeat_at"] is not None or not wording_edits
            or set(checkpoint) - {"universal_extraction"} != {
                "normalized_document", "normalized_hash", "source_bound_rewrite",
            }):
        raise ValueError(_INVALID)

    # This checks the upstream draft, delivery receipts, prompt hashes and terminal error.
    marker, _, rounds, replay = _binding_evidence(cur, article, prior, HELD_REWRITE_PROFILE, lock=lock)
    if (replay is None or len(rounds) != 2 or replay.evidence["guard_version"] != auto._PROSE_PROMPT_VERSION
            or replay.evidence["draft_hash"] != digest_json(replay.response)):
        raise ValueError(_INVALID)
    descriptor = article["descriptor_source_snapshot_id"]
    captured = _source_evidence(cur, article, prior["source_revision_id"], descriptor, lock=lock)
    source = checkpoint["normalized_document"]
    if (marker["source_observation_id"] != str(captured["source_observation_id"])
            or normalize_captured_document(captured) != source):
        raise ValueError(_INVALID)
    draft = replay.response
    version = replay.evidence["guard_version"]
    failures = auto.failed_rewrite_passages(source, draft, prompt_version=version)
    if (not failures or failures[0]["code"] != prior["error_code"]
            or any(failure["code"] not in allowed for failure in failures)):
        raise ValueError(_INVALID)
    rejected = {failure["path"] for failure in failures}
    metadata_paths = auto.bulletin_metadata_paths(source)
    bulletin_labels = None
    if metadata_paths and failures != [{"path": metadata_paths[1], "code": _UNCHANGED}]:
        metadata_paths = []
    if metadata_paths:
        draft = _restore_bulletin_metadata(cur, prior, source, replay, failures, metadata_paths)
        bulletin_labels = {path: [_get(source, path)] for path in metadata_paths}
        version = auto.BULLETIN_INDEX_GUARD
    reply, paths = _apply_wording_edits(
        source, draft, wording_edits, rejected=rejected.difference(metadata_paths), invalid=_INVALID,
        preserve_reasons=True, successor_guard=version if metadata_paths else None,
        universal_extraction=checkpoint.get("universal_extraction"),
    )
    options = {"prompt_version": version, "profile_version": SOURCE_BOUND_CORRECTION_PROFILE}
    document = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, document, response=reply, **options)
    if not validation.passed:
        raise ValueError(_INVALID)
    extraction = universal_validation.verified_extraction(checkpoint, captured, source)
    _check_recovered_document(
        source, document, validation, version, article["canonical_article_id"], retained_labels=bulletin_labels,
        universal_extraction=extraction,
    )
    evidence = {
        "prior_job_id": str(prior["source_fetch_job_id"]), "prior_error_code": prior["error_code"],
        "descriptor_snapshot_id": str(descriptor), "source_observation_id": marker["source_observation_id"],
        "prior_evidence_hash": marker["prior_evidence_hash"], "prior_draft_hash": replay.evidence["draft_hash"],
        "correction_hash": digest_json(replay.evidence), "archived_attempts": store._correction_round_bindings(rounds),
        "guard_version": version, "rejected_paths": sorted(rejected), "wording_edits": wording_edits,
        "repaired_document_hash": digest_json(document), "repaired_response_hash": digest_json(reply),
        "paths": paths, "new_model_dispatches": 0,
    }
    if metadata_paths:
        evidence.update(prior_guard_version=replay.evidence["guard_version"], retained_metadata_paths=metadata_paths)
        evidence["paths"] = paths + metadata_paths
    return _Plan(source, document, validation, evidence, _key(article, captured, PROFILE), rounds[-1], reply,
                 universal_extraction=extraction)


def _verify_feedback_checkpoint(job):
    """Only the original pooled v9 edit and its single v11 follow-up are eligible."""
    checkpoint = job["checkpoint"]
    marker = checkpoint.get("source_bound_rewrite")
    if not isinstance(marker, dict) or marker.get("draft_format") != HELD_PASSAGE_FORMAT:
        raise ValueError(_INVALID)
    keys = {"source_bound_rewrite", "refresh_actor", "refresh_reason", "normalized_document", "normalized_hash"}
    patch_keys = {"draft", "targets"}
    if job["rewrite_profile_version"] == HELD_EDIT_PROFILE:
        keys.update(("candidate_revision_id", "rewrite_error_code", "validation_hash", "workshop_quality"))
        if (job["status"] != "needs_review" or job["phase"] != "publishing" or job["error_code"] != WORDING_LOW
                or checkpoint.get("rewrite_error_code") is not None or marker.get("prior_rewrite_profile") != HELD_PATCH_PROFILE
                or not all(marker.get(key) for key in ("wording_paths", "rejected_paths", "rejection_codes"))):
            raise ValueError(_INVALID)
    else:
        patch_keys.add("feedback")
    if (job["source_version"] != "lifecycle-v1" or job["max_attempts"] != 1 or job["lease_token"] != 1
            or job["lease_expires_at"] is not None or job["heartbeat_at"] is not None
            or set(checkpoint) - {"universal_extraction"} != keys
            or not _valid_audit(checkpoint["refresh_actor"], checkpoint["refresh_reason"])
            or type(marker.get("version")) is not int or marker["version"] != 1
            or type(marker.get("prior_generation")) is not int
            or not isinstance(marker.get("patch"), dict) or set(marker["patch"]) != patch_keys):
        raise ValueError(_INVALID)
    return marker


def _verify_feedback_prompt(job, attempt):
    checkpoint = job["checkpoint"]
    profile = job["rewrite_profile_version"]
    context = rewrite_prompt_context(profile, checkpoint, None)
    version = auto._auto_prompt_version(
        checkpoint["normalized_document"], context=context, profile_version=profile, prompt_hash=attempt["prompt_hash"],
    )
    if (version != auto._PROSE_PROMPT_VERSION or job["created_at"] is None or attempt["created_at"] is None
            or attempt["dispatched_at"] is None or attempt["completed_at"] is None
            or not job["created_at"] <= attempt["created_at"] <= attempt["dispatched_at"] <= attempt["completed_at"]):
        raise ValueError(_INVALID)
    return version, context


def _repair_expired_feedback(cur, article, prior, *, lock, wording_edits):
    """Keep the no-reply feedback job as audit parent and edit only its verified v9 selection."""
    marker = _verify_feedback_checkpoint(prior)
    checkpoint = prior["checkpoint"]
    if (not wording_edits or marker.get("prior_rewrite_profile") != HELD_EDIT_PROFILE
            or checkpoint["normalized_hash"] != digest_json(checkpoint["normalized_document"])
            or cur.execute("SELECT 1 FROM canonical_article_revisions WHERE transformation_key=%s",
                           (prior["transformation_key"],)).fetchone()):
        raise ValueError(_INVALID)
    lost = _single_attempt(cur, prior, lock=lock)
    if (lost["source_fetch_job_id"] != prior["source_fetch_job_id"] or lost["attempt_number"] != 1
            or lost["lease_token"] != prior["lease_token"] or lost["profile_version"] != HELD_FEEDBACK_PROFILE
            or lost["provider"] != "openai" or lost["model"] != OPENAI_MODEL
            or lost["status"] != "ambiguous" or lost["error_code"] != "MODEL_DELIVERY_AMBIGUOUS"
            or lost["input_hash"] != checkpoint["normalized_hash"]
            or any(lost[key] is not None for key in ("response", "response_hash", "canonical_article_revision_id"))):
        raise ValueError(_INVALID)

    # Recompute the feedback patch, including its draft, from the successful edit and all its ancestors.
    try:
        edit = _verify_held_binding(cur, prior, article, lock_prior=lock)
        _verify_feedback_checkpoint(edit)
        feedback_version, _ = _verify_feedback_prompt(prior, lost)
        candidate, attempt = _verified_candidate(cur, edit, lock=lock)
        version, context = _verify_feedback_prompt(edit, attempt)
    except ValueError as error:
        raise ValueError(_INVALID) from error
    captured = _source_evidence(
        cur, article, prior["source_revision_id"], article["descriptor_source_snapshot_id"], lock=lock,
    )
    source = candidate["normalized_source_document"]
    binding = _binding_marker(edit, captured, [attempt], candidate)
    if (source != checkpoint["normalized_document"] or normalize_captured_document(captured) != source
            or any(marker.get(key) != value for key, value in binding.items())
            or candidate["model_metadata"] != _archived_metadata(attempt, version)
            or attempt["completed_at"] > prior["created_at"]):
        raise ValueError(_INVALID)
    draft = resolve_rewrite_response(source, attempt["response"], HELD_EDIT_PROFILE, context)
    if draft != marker["patch"]["draft"]:
        raise ValueError(_INVALID)
    reply, paths = _apply_wording_edits(
        source, draft, wording_edits, invalid=_INVALID, universal_extraction=checkpoint.get("universal_extraction"),
    )
    details = {
        "wording_edits": wording_edits, "prior_draft_hash": digest_json(draft),
        "archived_edit": {
            "job_id": marker["prior_job_id"], "checkpoint_hash": digest_json(edit["checkpoint"]),
            "job_error_code": edit["error_code"], **_delivery_receipt(edit, attempt),
        },
        "ambiguous_feedback": {
            "binding_hash": digest_json(marker), "guard_version": feedback_version,
            "attempt": store._correction_round_bindings([lost])[0], **_delivery_receipt(prior, lost),
        },
    }
    return _candidate_repair_plan(article, prior, captured, candidate, attempt, reply, paths, version, details)


def _rebuild(cur, article, prior, *, lock, wording_edits=None):
    if (not prior or prior["job_kind"] != "article" or prior["retryable"] or prior["retry_count"] != 1
            or prior["lease_owner"] is not None or prior["next_attempt_at"] is not None
            or prior["source_revision_id"] != article["current_source_revision_id"]
            or prior["canonical_article_id"] != article["canonical_article_id"]
            or prior["canonical_vehicle_id"] != article["vehicle_id"] or prior["provider_slug"] != article["provider_slug"]
            or prior["source_vehicle_ref"] != article["source_vehicle_ref"]
            or prior["source_article_ref"] != article["source_article_ref"]
            or prior["normalization_version"] != article["target_normalization_version"]):
        raise ValueError(_INVALID)
    checkpoint = prior["checkpoint"]
    marker = checkpoint.get("source_bound_rewrite")
    extraction = checkpoint.get("universal_extraction")
    if "universal_extraction" in checkpoint and not isinstance(extraction, dict):
        raise ValueError(_INVALID)
    profile = prior["rewrite_profile_version"]
    if profile == SOURCE_BOUND_REWRITE_PROFILE:
        return _repair_bound_draft(cur, article, prior, lock=lock, wording_edits=wording_edits)
    if profile == SOURCE_BOUND_CORRECTION_PROFILE:
        return _repair_sentence_draft(cur, article, prior, lock=lock, wording_edits=wording_edits)
    failure = (profile, prior["status"], prior["phase"], prior["error_code"])
    if failure == (HELD_FEEDBACK_PROFILE, "dead_letter", "rewriting", "LEASE_ATTEMPTS_EXHAUSTED"):
        return _repair_expired_feedback(cur, article, prior, lock=lock, wording_edits=wording_edits)
    rollout = profile == AUTOMATIC_REWRITE_PROFILE
    failed_rollout = (
        rollout and prior["status"] == "dead_letter" and prior["phase"] == "validating"
        and (prior["error_code"] in _ROLLOUT_ERRORS or prior["error_code"] in (_SLOT_MISMATCH, _TECHNICAL))
        and "rewrite_failure" not in prior["checkpoint"]
    )
    compact = profile == HELD_REWRITE_PROFILE
    failed_selection = wording_edits is not None and failure in (
        (HELD_PATCH_PROFILE, "dead_letter", "validating", _UNCHANGED),
        (HELD_EDIT_PROFILE, "dead_letter", "validating", _UNCHANGED),
    )
    if rollout:
        hold = failure == (AUTOMATIC_REWRITE_PROFILE, "needs_review", "publishing", WORDING_LOW)
        if not wording_edits or not (hold or failed_rollout):
            raise ValueError(_INVALID)
    elif not isinstance(marker, dict):
        raise ValueError(_INVALID)
    elif compact:
        if not wording_edits or prior["lease_token"] != 1 or prior["lease_expires_at"] is not None:
            raise ValueError(_INVALID)
    elif failed_selection:
        if prior["lease_token"] != 1 or prior["lease_expires_at"] is not None:
            raise ValueError(_INVALID)
        if profile == HELD_PATCH_PROFILE:
            if "draft_format" in marker or marker.get("prior_rewrite_profile") != HELD_REWRITE_PROFILE:
                raise ValueError(_INVALID)
        elif (marker.get("draft_format") != HELD_PASSAGE_FORMAT or marker.get("prior_rewrite_profile") != HELD_PATCH_PROFILE
              or not marker.get("rejected_paths") or "wording_paths" in marker):
            raise ValueError(_INVALID)
    elif wording_edits is not None:
        legacy_patch = ("draft_format" not in marker
                        and failure == (HELD_PATCH_PROFILE, "needs_review", "publishing", WORDING_LOW))
        scoped_edit = marker.get("draft_format") == HELD_PASSAGE_FORMAT and failure in (
            (HELD_EDIT_PROFILE, "needs_review", "publishing", WORDING_LOW),
            (HELD_FEEDBACK_PROFILE, "needs_review", "publishing", WORDING_LOW),
            (HELD_FEEDBACK_PROFILE, "dead_letter", "validating", _UNCHANGED),
        )
        if not (legacy_patch or scoped_edit):
            raise ValueError(_INVALID)
    elif failure == (HELD_FEEDBACK_PROFILE, "needs_review", "publishing", WORDING_LOW):
        select = _recast_held_steps
    elif (failure == (HELD_EDIT_PROFILE, "dead_letter", "validating", _UNCHANGED)
          and marker.get("draft_format") == HELD_PASSAGE_FORMAT):
        select = _recover_model_legend
    elif (failure == (HELD_PATCH_PROFILE, "dead_letter", "validating", _UNCHANGED)
          and marker.get("draft_format") == "held-passages-v2"):
        select = _recover_compact_sides
    elif failure == (HELD_PATCH_PROFILE, "dead_letter", "publishing", _CLAUSE) and "draft_format" not in marker:
        select = _reselect
    else:
        raise ValueError(_INVALID)
    try:
        if rollout:
            marker, candidate, attempt = _rollout_binding(cur, article, prior, lock=lock)
        elif compact:
            candidate, attempt = verify_compact_parent(cur, article, prior, lock=lock)
        else:
            _verify_held_binding(cur, prior, article)
    except ValueError as error:
        raise ValueError(_INVALID) from error
    descriptor = article["descriptor_source_snapshot_id"]
    captured = _source_evidence(cur, article, prior["source_revision_id"], descriptor, lock=lock)
    if not (compact or rollout):
        candidate, attempt = _verified_candidate(cur, prior, lock=lock)
    if (str(captured["source_observation_id"]) != marker["source_observation_id"]
            or normalize_captured_document(captured) != candidate["normalized_source_document"]):
        raise ValueError(_INVALID)
    source = candidate["normalized_source_document"]
    vehicle = captured["captured_context"].get("vehicle") if rollout else None
    if rollout and not isinstance(vehicle, dict):
        raise ValueError(_INVALID)
    context = rewrite_prompt_context(profile, prior["checkpoint"], vehicle)
    version = auto._auto_prompt_version(
        source, context=context, profile_version=profile, prompt_hash=attempt["prompt_hash"],
    )
    if version is None:
        raise ValueError(_INVALID)
    saved_version = version
    if rollout:
        receipt = _rollout_evidence(prior, marker, captured, candidate, attempt, version)
        draft = attempt["response"]
        rejected = set()
        if failed_rollout and prior["error_code"] == _SLOT_MISMATCH:
            draft, rejected, receipt["slot_repair"] = _restore_rollout_list_id(source, draft, prompt_version=version)
        else:
            if failed_rollout:
                rejected = _failed_rollout_paths(source, draft, prompt_version=version, error_code=prior["error_code"])
            if auto._keeps_authored_note_labels(version):
                draft = auto._restore_authored_note_labels(source, draft)
        scope_rejected = _rollout_scope_paths(source, draft, rejected) if failed_rollout else set()
        reply, paths = _apply_wording_edits(
            source, draft, wording_edits, rejected=rejected | scope_rejected, invalid=_INVALID, preserve_reasons=True,
            universal_extraction=extraction,
        )
    elif compact:
        draft, rejected = select_compact_draft(source, attempt["response"], prompt_version=version)
        reply, paths = _apply_wording_edits(
            source, draft, wording_edits, rejected=rejected, invalid=_INVALID, universal_extraction=extraction,
        )
    elif failed_selection:
        if candidate["model_metadata"] != _archived_metadata(attempt, version):
            raise ValueError(_INVALID)
        draft, rejected = _failed_selection(source, attempt["response"], profile, context, prompt_version=version)
        reply, paths = _apply_wording_edits(
            source, draft, wording_edits, rejected=rejected, invalid=_INVALID, universal_extraction=extraction,
        )
    elif wording_edits is not None:
        reply, paths = _repair_held_wording(cur, prior, candidate, attempt, context, wording_edits)
    else:
        if select is _recover_model_legend:
            if version != auto._PROSE_PROMPT_VERSION:
                raise ValueError(_INVALID)
            version = auto.MODEL_LEGEND_GUARD
        reply, paths = select(source, attempt["response"], context)
    details = {}
    if rollout:
        details["rollout"] = receipt
        if scope_rejected:
            details["scope_rejected_paths"] = sorted(scope_rejected)
    if failed_rollout or failed_selection or compact:
        details.update(prior_draft_hash=digest_json(draft), rejected_paths=sorted(rejected))
    if wording_edits is not None:
        details["wording_edits"] = wording_edits
    if version != saved_version:
        details["prior_guard_version"] = saved_version
    return _candidate_repair_plan(article, prior, captured, candidate, attempt, reply, paths, version, details)


def _candidate_repair_plan(article, prior, captured, candidate, attempt, reply, paths, version, details):
    source = candidate["normalized_source_document"]
    descriptor = article["descriptor_source_snapshot_id"]
    # Replay the draft's profile even when a later feedback job owns the article.
    profile = candidate["rewrite_profile_version"]
    # The compact selector has already resolved the ordinal choices into a full reply.
    options = {"prompt_version": version, "profile_version": PROFILE if profile == HELD_REWRITE_PROFILE else profile}
    document = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, document, response=reply, **options)
    if not validation.passed:
        raise ValueError(_INVALID)
    evidence = {
        **details,
        "prior_job_id": str(prior["source_fetch_job_id"]),
        "prior_revision_id": str(candidate["canonical_article_revision_id"]),
        "descriptor_snapshot_id": str(descriptor), "source_observation_id": str(captured["source_observation_id"]),
        "prior_document_hash": candidate["rewrite_result_hash"], "prior_validation_hash": candidate["validation_hash"],
        "prior_checkpoint_hash": digest_json(prior["checkpoint"]), "prior_error_code": prior["error_code"],
        "archived_attempt": store._correction_round_bindings([attempt])[0],
        "archived_input_hash": attempt["input_hash"], "guard_version": version,
        "repaired_document_hash": digest_json(document), "repaired_response_hash": digest_json(reply),
        "paths": paths, "new_model_dispatches": 0,
    }
    extraction = universal_validation.verified_extraction(prior["checkpoint"], captured, source)
    _check_recovered_document(
        source, document, validation, version, candidate["canonical_article_revision_id"],
        retained_labels=reviewed_labels(source, evidence), universal_extraction=extraction,
    )
    return _Plan(source, document, validation, evidence, _key(article, captured, PROFILE), attempt, reply,
                 universal_extraction=extraction)


def reviewed_labels(source, evidence):
    """Recompute bound labels only from the verified successor and its source."""
    version = evidence.get("guard_version")
    if version == auto.BULLETIN_INDEX_GUARD or version in _BOUND_LABEL_GUARDS:
        paths = auto._V55_RETENTION_GUARDS[version](source)
        key = "retained_metadata_paths" if version == auto.BULLETIN_INDEX_GUARD else _BOUND_LABEL_GUARDS[version][0]
        if not paths or paths != evidence.get(key):
            raise ValueError(_INVALID)
        return {path: [_get(source, path)] for path in paths}
    if "rollout" not in evidence:
        return {}
    return {
        path: [title] for path in evidence["paths"]
        if (title := authored_replacement_title(_get(source, path)))
    }


def _check_recovered_document(source, document, validation, version, revision_id, *, retained_labels=None,
                              universal_extraction=None):
    auto.require_current_publication_checks(source, document, saved_prompt_version=version)
    rewritten = validation.report["changed_prose_slots"]
    auto.require_distinct_generated_introduction(source, document, rewritten_paths=rewritten)
    auto.require_preserved_display_quotations(source, document, rewritten_paths=rewritten)
    auto.require_required_procedure_actions(source, document, rewritten_paths=rewritten)
    auto.require_component_installation_modality(source, document, rewritten_paths=rewritten)
    require_authored_procedure_scope(source, document, rewritten_paths=rewritten)
    _, scores = universal_validation.reader_projection(
        {"universal_extraction": universal_extraction}, source, document, revision_id,
    )
    return require_workshop_revision(source, document, revision_id, retained_labels=retained_labels, field_scores=scores)


def _archived_held_parent(cur, job, candidate, *, profile, method, checkpoint, invalid):
    """A replay has one audited parent and no delivery of its own."""
    audit = job["checkpoint"].get(checkpoint)
    metadata = candidate["model_metadata"]
    if (not isinstance(audit, dict) or set(audit) != {"actor", "reason", "evidence"}
            or not _valid_audit(audit["actor"], audit["reason"]) or not isinstance(audit["evidence"], dict)
            or metadata != {"transformation_method": method, "model": OPENAI_MODEL,
                            "profile_version": profile, checkpoint: audit}
            or job["source_version"] != method or job["rewrite_profile_version"] != profile
            or job["max_attempts"] != 1 or job["retry_count"] != 0
            or any(candidate[key] != job[key] for key in (
                "source_revision_id", "canonical_article_id", "normalization_version",
                "transformation_key", "rewrite_profile_version",
            ))
            or cur.execute("""SELECT 1 FROM canonical_article_rewrite_attempts
                WHERE source_fetch_job_id=%s OR canonical_article_revision_id=%s LIMIT 1""",
                (job["source_fetch_job_id"], candidate["canonical_article_revision_id"])).fetchone()):
        raise ValueError(invalid)
    try:
        prior_id = UUID(audit["evidence"]["prior_job_id"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(invalid) from None
    prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (prior_id,)).fetchone()
    return prior, audit["evidence"]


def resolve_held_patch_recovery(cur, job, article, candidate, *, publishing=False):
    """Recreate the exact selection for publication and subsequent evidence reads."""
    if publishing and (not transform_owner_matches(article, job) or article["current_canonical_revision_id"] is not None):
        raise ValueError(_STALE)
    prior, evidence = _archived_held_parent(
        cur, job, candidate, profile=PROFILE, method=METHOD, checkpoint=CHECKPOINT, invalid=_INVALID,
    )
    plan = _rebuild(cur, article, prior, lock=publishing, wording_edits=evidence.get("wording_edits"))
    if (job.get("checkpoint", {}).get("universal_extraction") != plan.universal_extraction
            or plan.evidence != evidence or job["request_generation"] != prior["request_generation"] + 1
            or job["transformation_key"] != plan.key or job["source_revision_id"] != prior["source_revision_id"]
            or job["canonical_article_id"] != prior["canonical_article_id"]
            or candidate["normalized_source_document"] != plan.source or candidate["canonical_document"] != plan.document):
        raise ValueError(_INVALID)
    return plan


def recover_held_patch(repo, canonical_article_id, *, expected_job_id, expected_source_revision_id,
                       actor, reason, expected_repaired_hash=None, apply=False, hooks=None, wording_edits=None):
    """Preview a recovered document or publish the exact preview in a single transaction."""
    if not _valid_audit(actor, reason) or (apply and not expected_repaired_hash):
        raise ValueError(_INVALID)
    try:
        article_id = UUID(str(canonical_article_id))
        job_id = UUID(str(expected_job_id))
        source_id = UUID(str(expected_source_revision_id))
    except ValueError as error:
        raise ValueError(_INVALID) from error
    with repo.connect() as conn, _cursor(conn) as cur:
        if not apply:
            cur.execute("SET TRANSACTION READ ONLY")
        lock = " FOR UPDATE" if apply else ""
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s" + lock, (job_id,)).fetchone()
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s" + lock,
                              (article_id,)).fetchone()
        if (not prior or not article or article["current_source_revision_id"] != source_id
                or article["current_canonical_revision_id"] is not None or not transform_owner_matches(article, prior)
                or cur.execute("""SELECT 1 FROM source_fetch_jobs WHERE canonical_article_id=%s
                                  AND job_kind='article' AND status=ANY(%s) LIMIT 1""", (article_id, list(ACTIVE))).fetchone()
                or cur.execute("""SELECT 1 FROM canonical_article_revisions WHERE canonical_article_id=%s
                                  AND source_revision_id=%s AND status='published' LIMIT 1""", (article_id, source_id)).fetchone()):
            raise ValueError(_STALE)
        plan = _rebuild(cur, article, prior, lock=apply, wording_edits=wording_edits)
        output = plan.evidence["repaired_document_hash"]
        if expected_repaired_hash is not None and expected_repaired_hash != output:
            raise ValueError(_INVALID)
        if cur.execute("SELECT 1 FROM source_fetch_jobs WHERE transformation_key=%s", (plan.key,)).fetchone():
            raise ValueError(_STALE)
        revision = None
        if apply:
            revision = _publish_archived_reply_repair(
                cur, article, plan, profile=PROFILE, method=METHOD, checkpoint=CHECKPOINT,
                actor=actor, reason=reason, hooks=hooks,
            )
        return {"repaired_document_hash": output, "revision_id": str(revision) if revision else None,
                "paths": plan.evidence["paths"], "new_model_dispatches": 0}
