"""Stage a retained Terra draft or a targeted follow-up using verified unpublished evidence."""

from contextlib import nullcontext
from copy import deepcopy
from uuid import UUID

from . import article_lifecycle_store as store
from .article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE, HELD_PASSAGE_FORMAT, HELD_PATCH_PROFILE,
    HELD_REWRITE_PROFILE, NORMALIZATION_VERSION,
    SCOPED_HELD_FORMATS, SOURCE_BOUND_CORRECTION_PROFILE, SOURCE_BOUND_REWRITE_PROFILE, digest_json, transformation_key,
)
from .held_draft import _held_options, bind_selection, matches_patch_binding, patch_plan
from .openai_terra import OPENAI_MODEL
from .procedure_rewrite_auto import (
    _auto_prompt_version, failed_rewrite_passages, legacy_direction_spelling, render_auto,
)
from .procedure_rewrite_correction import rebuild_retained_correction
from .procedure_rewrite_sentence_correction import (
    MAX_SENTENCE_CORRECTION_CALLS, TERRA_DRAFT_METHODS, TERRA_SENTENCE_CORRECTION_METHOD, prior_statement_overflow,
)
from .source_job_persistence import (
    ACTIVE, STAGED_MEDIA_REFRESH, _cursor, _insert_source_bound_job, _result,
    source_bound_rewrite_source_allowed, transform_owner_matches,
)
from .workshop_quality import (
    WORDING_LOW, assess_workshop_revision, fixed_wording_below_minimum, wording_correction_paths,
)


def _verify_wording_hold(cur, prior, candidate):
    checkpoint = prior["checkpoint"]
    revision_id = candidate["canonical_article_revision_id"]
    if (prior["status"] != "needs_review" or prior["phase"] != "publishing"
            or prior["error_code"] != WORDING_LOW or checkpoint.get("rewrite_error_code")
            or candidate["status"] != "validated" or candidate["published_at"] is not None
            or checkpoint.get("candidate_revision_id") != str(revision_id)
            or candidate["model_metadata"].get("provider") != "openai"
            or candidate["model_metadata"].get("model") != OPENAI_MODEL
            or candidate["normalized_source_hash"] != checkpoint["normalized_hash"]
            or candidate["rewrite_result_hash"] != digest_json(candidate["canonical_document"])):
        raise ValueError("HELD_REWRITE_CANDIDATE_INVALID")
    validation = store.automatic_candidate_validation(cur, prior, candidate, require_current=True)
    from .universal_validation import reader_projection
    from .workshop_quality import wording_below_minimum

    _, scores = reader_projection(
        checkpoint, candidate["normalized_source_document"], candidate["canonical_document"], revision_id,
    )
    # Reconstruct the original scoring plan when reopening an older hold.
    saved = checkpoint.get("workshop_quality")
    quality = assess_workshop_revision(
        candidate["normalized_source_document"], candidate["canonical_document"], revision_id, field_scores=scores,
        check_passages=isinstance(saved, dict) and "passages_below_minimum" in saved,
    )
    if (not validation.passed or candidate["validation_report"] != validation.report
            or candidate["validation_hash"] != digest_json(validation.report)
            or checkpoint.get("validation_hash") != candidate["validation_hash"]
            or saved != quality
            or not wording_below_minimum(quality)):
        raise ValueError("HELD_REWRITE_CANDIDATE_INVALID")


def _verify_failed_correction(cur, prior, rounds):
    checkpoint = prior["checkpoint"]
    if (prior["rewrite_profile_version"] != SOURCE_BOUND_CORRECTION_PROFILE
            or prior["status"] != "dead_letter" or prior["phase"] != "rewriting"
            or checkpoint.get("candidate_revision_id") or not prior["error_code"]):
        raise ValueError("HELD_REWRITE_CORRECTION_INVALID")
    document = checkpoint["normalized_document"]
    binding, original = store._bound_correction_draft(cur, prior, document)
    if binding.get("correction_method") not in TERRA_DRAFT_METHODS:
        raise ValueError("HELD_REWRITE_CORRECTION_INVALID")
    store._validate_correction_rounds(
        rounds, binding=binding, model=OPENAI_MODEL, token=prior["lease_token"],
        input_hash=checkpoint["normalized_hash"], revision=None,
    )
    if prior["error_code"] == "REWRITE_CORRECTION_INPUT_LIMIT":
        if (binding["correction_method"] != TERRA_SENTENCE_CORRECTION_METHOD
                or binding["model_call_budget"] != MAX_SENTENCE_CORRECTION_CALLS
                or not prior_statement_overflow(
                    document, original["response"], attempts=rounds, preserve_notes=binding["preserve_notes"],
                )):
            raise ValueError("HELD_REWRITE_CORRECTION_INVALID")
        return
    replay = rebuild_retained_correction(
        document, original["response"], model_call_budget=binding["model_call_budget"], attempts=rounds,
        method=binding["correction_method"], preserve_notes=binding["preserve_notes"],
    )
    if replay.document is not None or replay.error_code != prior["error_code"]:
        raise ValueError("HELD_REWRITE_CORRECTION_INVALID")
    return replay


_REPLAY_ERRORS = frozenset({
    "REWRITE_DIRECTION_MUTATION", "REWRITE_SAFETY_MUTATION", "REWRITE_TECHNICAL_MUTATION",
    "REWRITE_ACTION_MUTATION", "REWRITE_PROSE_TOO_SIMILAR",
})


def _verify_rejected_candidate(prior, candidate, attempt):
    allowed = {"REWRITE_UNCHANGED", "REWRITE_DIRECTION_MUTATION"}
    if prior["rewrite_profile_version"] == HELD_REWRITE_PROFILE:
        allowed.update(_REPLAY_ERRORS)
    if prior["error_code"] not in allowed:
        raise ValueError("HELD_REWRITE_CANDIDATE_INVALID")
    _verify_rejected_state(prior, candidate, attempt)


def _verify_rejected_state(prior, candidate, attempt):
    """Once the caller admits the error, verify the rejected job still holds the unmodified source."""
    checkpoint = prior["checkpoint"]
    source = checkpoint["normalized_document"]
    if (prior["status"] != "dead_letter" or prior["phase"] != "validating"
            or checkpoint.get("rewrite_error_code") != prior["error_code"]
            or checkpoint.get("workshop_quality") is not None or checkpoint.get("validation_hash") is not None
            or attempt["status"] != "failed" or attempt["error_code"] != prior["error_code"]
            or candidate["status"] != "building" or candidate["published_at"] is not None
            or candidate["canonical_document"] != source or candidate["rewrite_result_hash"] != checkpoint["normalized_hash"]
            or candidate["validation_report"] != {} or candidate["validation_hash"] != digest_json({})):
        raise ValueError("HELD_REWRITE_CANDIDATE_INVALID")


def _verify_rejected_draft(prior, candidate, attempt):
    _verify_rejected_candidate(prior, candidate, attempt)
    source = prior["checkpoint"]["normalized_document"]
    version = _auto_prompt_version(
        source, context={}, prompt_hash=attempt["prompt_hash"], profile_version=HELD_REWRITE_PROFILE,
    )
    if version is None:
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    try:
        render_auto(source, attempt["response"], prompt_version=version, profile_version=HELD_REWRITE_PROFILE)
    except ValueError as error:
        if str(error) == prior["error_code"]:
            return
    raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")


def _verify_rejected_targets(source, response, patch, *, error_code, prompt_version=None):
    """Reproduce the recorded error and every subsequent rejected passage."""
    plan, options = _held_options(source, response, prompt_version=prompt_version)
    draft = deepcopy(patch["draft"])

    def errors():
        failures = failed_rewrite_passages(source, draft, prompt_version=plan["prompt_version"])
        return {failure["path"]: failure["code"] for failure in failures}

    # Localization leaves source text in each rejected slot. Overlapping, valid
    # passages can also be targets, but must not obscure other technical errors.
    placeholders = errors()
    if (not placeholders or set(placeholders.values()) != {"REWRITE_UNCHANGED"}
            or not placeholders.keys() <= options.keys() or not placeholders.keys() <= set(patch["targets"])):
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    rows = [row for row in draft["replacements"] if row["path"] in placeholders]
    # The job records the first error in source order. Later passages may fail
    # different checks, but each must reproduce its own reason on all three tries.
    outcomes = []
    for column in zip(*(options[row["path"]] for row in rows), strict=True):
        for row, text in zip(rows, column, strict=True):
            row["text"] = text
        outcomes.append(errors())
    first, second, third = outcomes
    if (first.keys() != placeholders.keys() or first[rows[0]["path"]] != error_code
            or not set(first.values()) <= _REPLAY_ERRORS or first != second or first != third):
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")


def _rejected_patch_binding(cur, prior, candidate, attempt):
    """Prove every rejected placeholder against the exact pooled patch or edit."""
    from .held_draft import _select_patch
    from .procedure_rewrite import resolve_rewrite_response, rewrite_prompt_context
    from .procedure_rewrite_full import _get

    _verify_rejected_candidate(prior, candidate, attempt)
    if (candidate["review_status"] != "UNREVIEWED" or store._latest_content_review(cur, candidate)
            or candidate["model_metadata"].get("transformation_method") is not None):
        raise ValueError("HELD_REWRITE_CANDIDATE_INVALID")
    checkpoint = prior["checkpoint"]
    source = checkpoint["normalized_document"]
    profile = prior["rewrite_profile_version"]
    context = rewrite_prompt_context(profile, checkpoint, None)
    if not context.get("publication_scope") or not context.get("pooled"):
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    version = _auto_prompt_version(
        source, context=context, prompt_hash=attempt["prompt_hash"], profile_version=profile,
    )
    if version is None:
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    try:
        resolve_rewrite_response(source, attempt["response"], profile, context)
    except ValueError as error:
        if str(error) != prior["error_code"]:
            raise ValueError("HELD_REWRITE_EVIDENCE_INVALID") from error
    else:
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")

    patch = context["patch"]
    codes = {path: set() for path in patch["targets"]}
    draft, rejected = _select_patch(
        source, attempt["response"], patch, published_labels=None, publication_scope=True, pooled=True,
        localize=True, failures_by_path=codes,
    )
    # Source copies are planning placeholders only. Every other row must pass,
    # and the worker will run strict selection again on the new alternatives.
    failures = failed_rewrite_passages(source, draft, prompt_version=version)
    if (not rejected or not rejected.issubset(patch["targets"])
            or {row["path"]: row["code"] for row in failures} != dict.fromkeys(rejected, "REWRITE_UNCHANGED")):
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    for previous, row in zip(patch["draft"]["replacements"], draft["replacements"], strict=True):
        if row["path"] in rejected and row != previous:
            raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    if profile == HELD_EDIT_PROFILE:
        # The verified v9 marker identifies the exact source placeholders
        # inherited from v6. A wording target cannot become a failed action.
        marker = checkpoint["source_bound_rewrite"]
        earlier = context.get("rejection_codes", {})
        placeholders = {
            row["path"] for row in patch["draft"]["replacements"]
            if row["action"] == "rewrite" and row["text"] == _get(source, row["path"])
        }
        if (marker.get("prior_rewrite_profile") != HELD_PATCH_PROFILE or not marker.get("wording_paths")
                or placeholders != earlier.keys() or not rejected <= placeholders
                or any("REWRITE_UNCHANGED" not in errors for errors in earlier.values())):
            raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    return _rejected_edit_plan(source, draft, rejected, codes, feedback=profile == HELD_EDIT_PROFILE)


def _rejected_edit_plan(source, draft, rejected, codes, *, feedback=False):
    """Keep accepted passages unless perfect placeholder repairs would still fall short."""
    from .held_draft import _editable, _plan

    overlap = wording_correction_paths(source, draft["replacements"], reopening=rejected)
    slots = _plan(source, draft=draft)["slots"]
    requested = rejected | overlap
    targets = [slot["path"] for slot in slots if _editable(slot) and slot["path"] in requested]
    failures = [path for path in targets if path in rejected]
    if set(failures) != rejected:
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    patch = {"draft": draft, "targets": targets}
    if feedback:
        if targets == failures:
            raise ValueError("WORDING_EDIT_NO_TARGETS")
        if fixed_wording_below_minimum(source, slots, None):
            raise ValueError("HELD_REWRITE_FIXED_WORDING")
        patch["feedback"] = {path: sorted(codes.get(path, ())) for path in targets}
        return {"patch": patch}
    result = {
        "patch": patch,
        "rejected_paths": failures,
        "rejection_codes": {path: sorted(codes[path]) for path in failures},
    }
    if targets != failures:
        result["wording_paths"] = [path for path in targets if path not in rejected]
    return result


def _patch_binding(cur, prior, candidate, rounds):
    if candidate is None or len(rounds) != 1 or prior["retry_count"] != 1:
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    attempt = rounds[0]
    checkpoint = prior["checkpoint"]
    revision = candidate["canonical_article_revision_id"]
    metadata = candidate["model_metadata"]
    profile = prior["rewrite_profile_version"]
    if (any(candidate[field] != prior[field] for field in (
                "canonical_article_id", "source_revision_id", "rewrite_profile_version", "normalization_version",
                "transformation_key",
            ))
            or attempt["canonical_article_revision_id"] != revision or checkpoint.get("candidate_revision_id") != str(revision)
            or attempt["profile_version"] != profile or metadata.get("profile_version") != profile
            or attempt["attempt_number"] != 1 or not 1 <= attempt["lease_token"] <= prior["lease_token"]
            or attempt["dispatched_at"] is None or attempt["completed_at"] is None
            or attempt["completed_at"] < attempt["dispatched_at"]
            or metadata.get("model") != OPENAI_MODEL or metadata.get("provider") != "openai"
            or attempt["prompt_hash"] != metadata.get("prompt_hash")
            or attempt["input_hash"] != checkpoint["normalized_hash"]
            or candidate["normalized_source_hash"] != checkpoint["normalized_hash"]
            or candidate["normalized_source_document"] != checkpoint["normalized_document"]):
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    evidence = {
        "prior_candidate_revision_id": str(revision),
        "prior_attempt_id": str(attempt["rewrite_attempt_id"]),
        "prior_response_hash": attempt["response_hash"],
    }
    if prior["error_code"] == WORDING_LOW:
        if attempt["status"] != "succeeded" or attempt["error_code"] is not None:
            raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
        _verify_wording_hold(cur, prior, candidate)
    elif profile in (HELD_PATCH_PROFILE, HELD_EDIT_PROFILE) and prior["error_code"] == "REWRITE_UNCHANGED":
        return {**evidence, **_rejected_patch_binding(cur, prior, candidate, attempt)}
    elif profile == HELD_REWRITE_PROFILE:
        _verify_rejected_draft(prior, candidate, attempt)
    else:
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    source = checkpoint["normalized_document"]
    if profile in (HELD_PATCH_PROFILE, HELD_EDIT_PROFILE):
        from . import phrase_edit
        from .procedure_rewrite import resolve_rewrite_response, rewrite_prompt_context

        context = rewrite_prompt_context(profile, checkpoint, None)
        draft = resolve_rewrite_response(source, attempt["response"], profile, context)
        if profile == HELD_EDIT_PROFILE:
            patch = phrase_edit.feedback_plan(
                source, draft, attempt["response"], checkpoint["source_bound_rewrite"], labels=None,
            )
        else:
            patch = phrase_edit.edit_plan(cur, prior, draft, attempt["response"])
    else:
        version = _auto_prompt_version(
            source, context={}, prompt_hash=attempt["prompt_hash"], profile_version=profile,
        )
        if version is None:
            raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
        patch = patch_plan(source, attempt["response"], prompt_version=version)
        if prior["error_code"] in _REPLAY_ERRORS:
            _verify_rejected_targets(
                source, attempt["response"], patch, error_code=prior["error_code"], prompt_version=version,
            )
    return {**evidence, "patch": patch}


def _key(article, source, profile):
    return transformation_key(
        article["canonical_article_id"], source["source_fingerprint"], NORMALIZATION_VERSION, profile,
        projection_version=source["projection_version"],
    )


def _binding(cur, article, prior, profile):
    marker, key, _, _ = _binding_evidence(cur, article, prior, profile)
    return marker, key


def _binding_source(cur, article, prior, profile):
    """Verify ownership, the captured observation and current source rights."""
    allowed = {
        HELD_REWRITE_PROFILE: (AUTOMATIC_REWRITE_PROFILE, SOURCE_BOUND_REWRITE_PROFILE, SOURCE_BOUND_CORRECTION_PROFILE),
        HELD_PATCH_PROFILE: (HELD_REWRITE_PROFILE,),
        HELD_EDIT_PROFILE: (HELD_PATCH_PROFILE,),
        HELD_FEEDBACK_PROFILE: (HELD_EDIT_PROFILE,),
    }[profile]
    if (prior is None or prior["job_kind"] != "article" or prior["retryable"]
            or prior["next_attempt_at"] is not None or prior["lease_owner"] is not None
            or prior["rewrite_profile_version"] not in allowed
            or prior["normalization_version"] != NORMALIZATION_VERSION
            or article["target_normalization_version"] != NORMALIZATION_VERSION
            or prior["canonical_article_id"] != article["canonical_article_id"]
            or prior["source_revision_id"] != article["current_source_revision_id"]
            or prior["canonical_vehicle_id"] != article["vehicle_id"]
            or prior["provider_slug"] != article["provider_slug"]
            or prior["source_vehicle_ref"] != article["source_vehicle_ref"]
            or prior["source_article_ref"] != article["source_article_ref"]):
        raise ValueError("HELD_REWRITE_STALE")
    checkpoint = prior["checkpoint"]
    if (STAGED_MEDIA_REFRESH in checkpoint or "correction_recovery" in checkpoint
            or not isinstance(checkpoint.get("normalized_document"), dict)
            or checkpoint.get("normalized_hash") != digest_json(checkpoint["normalized_document"])):
        raise ValueError("HELD_REWRITE_STALE")
    source = cur.execute("""
        SELECT s.source_fingerprint, s.projection_version,
               o.source_observation_id, o.source_fetch_job_id, o.request_generation
        FROM canonical_article_source_revisions s
        JOIN canonical_article_source_observations o USING (canonical_article_id, source_revision_id)
        WHERE s.source_revision_id=%s AND s.canonical_article_id=%s
        ORDER BY o.captured_at, o.source_observation_id LIMIT 1
    """, (prior["source_revision_id"], prior["canonical_article_id"])).fetchone()
    if source is None or prior["transformation_key"] != _key(article, source, prior["rewrite_profile_version"]):
        raise ValueError("HELD_REWRITE_STALE")
    observation = (source["source_observation_id"], source["source_fetch_job_id"], source["request_generation"])
    if not source_bound_rewrite_source_allowed(
        cur, article, prior["source_revision_id"], predecessor_observation=observation,
        require_current_observation_scope=True,
    ):
        raise ValueError("HELD_REWRITE_SOURCE_UNAVAILABLE")
    if profile != HELD_REWRITE_PROFILE:
        # Each predecessor retains its evidence after the new job takes the current pointer.
        _verify_held_binding(cur, prior, article)
    else:
        store._require_source_bound_rewrite_rights(cur, prior, article)
    return source


def _binding_marker(prior, source, rounds, candidate):
    """Bind the observation to a verified transcript and its original candidate."""
    checkpoint = prior["checkpoint"]
    return {
        "version": 1, "prior_job_id": str(prior["source_fetch_job_id"]),
        "prior_generation": prior["request_generation"], "prior_rewrite_profile": prior["rewrite_profile_version"],
        "source_revision_id": str(prior["source_revision_id"]), "source_hash": checkpoint["normalized_hash"],
        "source_observation_id": str(source["source_observation_id"]),
        "prior_evidence_hash": digest_json([
            prior["error_code"], checkpoint, store._correction_round_bindings(rounds),
            candidate["rewrite_result_hash"] if candidate else None,
        ]),
    }


def _binding_evidence(cur, article, prior, profile, *, lock=False):
    """Share the verified transcript with editors without replaying the correction twice."""
    source = _binding_source(cur, article, prior, profile)
    rounds = cur.execute("""
        SELECT * FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s
        ORDER BY attempt_number, lease_token
    """ + (" FOR UPDATE" if lock else ""), (prior["source_fetch_job_id"],)).fetchall()
    if not rounds or any(
        (profile == HELD_REWRITE_PROFILE and row["status"] != "succeeded")
        or row["model"] != OPENAI_MODEL or row["provider"] != "openai" or not isinstance(row["response"], dict)
        or row["response_hash"] != digest_json(row["response"]) for row in rounds
    ):
        raise ValueError("HELD_REWRITE_EVIDENCE_INVALID")
    candidate = cur.execute("SELECT * FROM canonical_article_revisions WHERE transformation_key=%s",
                            (prior["transformation_key"],)).fetchone()
    patch = {}
    replay = None
    if profile != HELD_REWRITE_PROFILE:
        patch = _patch_binding(cur, prior, candidate, rounds)
    elif candidate is None:
        replay = _verify_failed_correction(cur, prior, rounds)
    else:
        _verify_wording_hold(cur, prior, candidate)
    marker = _binding_marker(prior, source, rounds, candidate)
    if "universal_extraction" in prior["checkpoint"]:
        marker["extraction_digest"] = digest_json(prior["checkpoint"]["universal_extraction"])
    marker.update(patch)
    if "patch" in marker:
        marker["patch"] = bind_selection(marker["patch"])
    if profile in (HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE):
        marker["draft_format"] = HELD_PASSAGE_FORMAT
    return marker, _key(article, source, profile), rounds, replay


def _matches_binding(job, expected):
    marker = job["checkpoint"].get("source_bound_rewrite")
    if not isinstance(marker, dict):
        return False
    patch = marker.get("patch")
    if isinstance(patch, dict) and "selection" in patch and marker.get("draft_format") != HELD_PASSAGE_FORMAT:
        return False
    if job["rewrite_profile_version"] == HELD_PATCH_PROFILE and "draft_format" in marker:
        if marker["draft_format"] not in SCOPED_HELD_FORMATS:
            return False
        expected = {**expected, "draft_format": marker["draft_format"]}
    if "wording_paths" in expected and "wording_paths" not in marker:
        # Earlier edits requested just the failed rows. Reproduce their
        # exact ordinal mapping for retries and saved-reply validation.
        expected = dict(expected)
        del expected["wording_paths"]
        expected["patch"] = {**expected["patch"], "targets": expected["rejected_paths"]}
        expected["patch"].pop("selection", None)
    return matches_patch_binding(marker, expected, "patch")


def _verify_held_binding(cur, job, article, *, lock_prior=False):
    """Return the exact verified predecessor for callers that need its archived draft."""
    checkpoint = job["checkpoint"]
    marker = checkpoint.get("source_bound_rewrite")
    try:
        prior_id = UUID(marker["prior_job_id"])
    except (TypeError, ValueError, KeyError, AttributeError):
        raise ValueError("HELD_REWRITE_STALE") from None
    if (job["max_attempts"] != 1 or marker.get("prior_generation") != job["request_generation"] - 1
            or STAGED_MEDIA_REFRESH in checkpoint or "new_article_rollout" in checkpoint):
        raise ValueError("HELD_REWRITE_STALE")
    # Manual replay already holds the article. Avoid waiting on a scheduler locking jobs first.
    lock = " FOR SHARE NOWAIT" if lock_prior else ""
    prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s" + lock, (prior_id,)).fetchone()
    # A v2 patch is bound to the exact rows selected by its original v5
    # draft, including any source placeholders rejected under that grammar.
    legacy = job["rewrite_profile_version"] == HELD_PATCH_PROFILE and marker.get("draft_format") == "held-passages-v2"
    with legacy_direction_spelling() if legacy else nullcontext():
        expected, key = _binding(cur, article, prior, job["rewrite_profile_version"])
    extraction = checkpoint.get("universal_extraction")
    extraction_digest = digest_json(extraction) if extraction is not None else None
    if (not _matches_binding(job, expected) or job["transformation_key"] != key
            or extraction_digest != expected.get("extraction_digest")
            or checkpoint.get("normalized_hash") != expected["source_hash"]):
        raise ValueError("HELD_REWRITE_STALE")
    return prior


def require_held_rewrite_rights(cur, job, article):
    """Recheck ownership, source visibility and the full ancestry before dispatch and publication."""
    if not transform_owner_matches(article, job) or article["current_canonical_revision_id"] is not None:
        raise ValueError("HELD_REWRITE_STALE")
    _verify_held_binding(cur, job, article)


def schedule_held_rewrite(
    repo, canonical_article_id, *, expected_job_id, expected_source_revision_id, actor, reason,
    apply=False, edit=False, feedback=False,
):
    """Preview or reserve one explicit operator job without changing the prior job or its draft."""
    if edit and feedback:
        raise ValueError("HELD_REWRITE_STALE")
    article_id, prior_id, source_id = (
        UUID(str(value)) for value in (canonical_article_id, expected_job_id, expected_source_revision_id)
    )
    if not all(isinstance(value, str) and value.strip() and len(value) <= limit and value.isprintable()
               for value, limit in ((actor, 256), (reason, 2048))):
        raise ValueError("HELD_REWRITE_AUDIT_INVALID")
    with repo.connect() as conn, _cursor(conn) as cur:
        if not apply:
            cur.execute("SET TRANSACTION READ ONLY")
        lock = " FOR UPDATE" if apply else ""
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s" + lock,
                            (prior_id,)).fetchone()
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s" + lock,
                              (article_id,)).fetchone()
        if prior is None or article is None or article["current_source_revision_id"] != source_id:
            raise ValueError("HELD_REWRITE_STALE")
        profile = HELD_PATCH_PROFILE if prior["rewrite_profile_version"] == HELD_REWRITE_PROFILE else HELD_REWRITE_PROFILE
        if edit:
            profile = HELD_EDIT_PROFILE
        elif feedback:
            profile = HELD_FEEDBACK_PROFILE
        marker, key = _binding(cur, article, prior, profile)
        generation = prior["request_generation"] + 1
        existing = cur.execute("SELECT * FROM source_fetch_jobs WHERE transformation_key=%s", (key,)).fetchone()
        if existing:
            if (not _matches_binding(existing, marker)
                    or existing["rewrite_profile_version"] != profile
                    or existing["request_generation"] != generation or existing["canonical_article_id"] != article_id
                    or existing["source_revision_id"] != source_id or not transform_owner_matches(article, existing)):
                raise ValueError("HELD_REWRITE_STALE")
            return _result(cur, article, existing)
        if (not transform_owner_matches(article, prior) or article["current_canonical_revision_id"] is not None
                or cur.execute("""SELECT 1 FROM canonical_article_revisions WHERE canonical_article_id=%s
                                AND source_revision_id=%s AND status='published'""", (article_id, source_id)).fetchone()):
            raise ValueError("HELD_REWRITE_STALE")
        if cur.execute("""SELECT 1 FROM source_fetch_jobs WHERE canonical_article_id=%s
                AND job_kind='article' AND status=ANY(%s)""", (article_id, list(ACTIVE))).fetchone():
            raise ValueError("HELD_REWRITE_BUSY")
        if profile != HELD_PATCH_PROFILE:
            from .procedure_rewrite import build_rewrite_prompt, rewrite_prompt_context

            context = rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
            prompt = build_rewrite_prompt(
                prior["checkpoint"]["normalized_document"], context=context, profile_version=profile,
            )
            if len(prompt.encode()) > 200 * 1024:
                raise ValueError("REWRITE_INPUT_LIMIT")
        if not apply:
            return None
        if profile == HELD_PATCH_PROFILE:
            marker["draft_format"] = HELD_PASSAGE_FORMAT
        checkpoint = {"source_bound_rewrite": marker, "refresh_actor": actor, "refresh_reason": reason}
        # A correction of a structured draft must pass the same field checks
        # as its predecessor, even if the pooled score was already above 90%.
        if "universal_extraction" in prior["checkpoint"]:
            checkpoint["universal_extraction"] = prior["checkpoint"]["universal_extraction"]
        job = _insert_source_bound_job(cur, article, source_id, key, generation, profile, checkpoint)
        cur.execute("""
            UPDATE canonical_articles SET current_job_id=%s, request_generation=%s,
                target_rewrite_profile_version=%s, updated_at=clock_timestamp()
            WHERE canonical_article_id=%s
        """, (job["source_fetch_job_id"], generation, profile, article_id))
        return _result(cur, article, job, True)
