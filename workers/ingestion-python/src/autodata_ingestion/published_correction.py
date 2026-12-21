"""Build one source-bound correction from a verified, rejected replacement."""

from . import article_lifecycle_store as store
from . import held_draft
from . import procedure_rewrite_auto as auto
from . import procedure_rewrite_full as full
from .article_lifecycle_types import (
    PUBLISHED_CORRECTION_PROFILE, PUBLISHED_EDIT_PROFILE, PUBLISHED_FEEDBACK_PROFILE, PUBLISHED_REWRITE_PROFILE, digest_json,
)
from .authored_procedure_scope import require_authored_procedure_scope
from .openai_terra import OPENAI_MODEL
from .procedure_rewrite import resolve_rewrite_response, rewrite_prompt_context
from .workshop_quality import WORDING_LOW, assess_workshop_revision, wording_correction_paths


_UNAVAILABLE = "PUBLISHED_CORRECTION_UNAVAILABLE"
_WORDING_PROFILES = (PUBLISHED_CORRECTION_PROFILE, PUBLISHED_EDIT_PROFILE, PUBLISHED_FEEDBACK_PROFILE)


def _verify_failed_candidate(prior, candidate, attempt):
    """A failed selection or rendering leaves a building copy of its source."""
    if (prior["phase"] != "validating" or prior["status"] != "dead_letter"
            or prior["checkpoint"].get("rewrite_error_code") != prior["error_code"]
            or attempt["error_code"] != prior["error_code"] or attempt["status"] != "failed"
            or candidate["status"] != "building" or candidate["canonical_document"] != candidate["normalized_source_document"]
            or candidate["validation_report"] != {}):
        raise ValueError(_UNAVAILABLE)


def _verify_failed_render(source, response, version, code):
    if code not in ("REWRITE_SPEC_SCOPE_MUTATION", "REWRITE_QUALIFIER_MUTATION", "REWRITE_PROSE_TOO_SIMILAR"):
        raise ValueError(_UNAVAILABLE)
    try:
        auto.render_auto(source, response, prompt_version=version, profile_version=PUBLISHED_REWRITE_PROFILE)
    except ValueError as error:
        if str(error) == code:
            return
    raise ValueError(_UNAVAILABLE)


def _verify_held_candidate(cur, prior, candidate, labels, response, version):
    if (prior["phase"] != "publishing" or candidate["status"] != "validated"
            or prior["checkpoint"].get("validation_hash") != candidate["validation_hash"]):
        raise ValueError(_UNAVAILABLE)
    validation = store.automatic_candidate_validation(
        cur, prior, candidate, require_current=prior["rewrite_profile_version"] in _WORDING_PROFILES,
    )
    if not validation.passed or validation.report != candidate["validation_report"]:
        raise ValueError(_UNAVAILABLE)
    source, document = candidate["normalized_source_document"], candidate["canonical_document"]
    if prior["status"] == "needs_review" and prior["error_code"] == WORDING_LOW:
        score = assess_workshop_revision(
            source, document, candidate["canonical_article_revision_id"], retained_labels=labels,
        )
        if (score == prior["checkpoint"].get("workshop_quality")
                and score["new_phrases"] * 100 < score["minimum"] * score["phrases"]):
            return
    if prior["status"] == "dead_letter" and prior["error_code"] == "REWRITE_CLAUSE_MUTATION":
        try:
            require_authored_procedure_scope(
                source, document, rewritten_paths=validation.report["changed_prose_slots"],
            )
        except ValueError as error:
            if str(error) == prior["error_code"]:
                return
    if prior["status"] == "dead_letter" and prior["error_code"] == "REWRITE_UNCHANGED":
        # Older supplemental checks treated a protected standalone Note: as copied prose.
        failures = auto.failed_rewrite_passages(source, response, prompt_version=None)
        protected = {
            slot["path"] for slot in auto._standalone_note_labels(full.prose_slots(source, include_cell_blocks=True))
            if full._get({"blocks": document["blocks"][1:]}, slot["path"]) == slot["text"]
        }
        if (auto._keeps_authored_note_labels(version) and failures
                and all(error["code"] == prior["error_code"] and error["path"] in protected for error in failures)
                and any(auto._has_spatial_scope(text) for text in full._strings(document))):
            auto.require_current_publication_checks(source, document, saved_prompt_version=version)
            return
    raise ValueError(_UNAVAILABLE)


def _verified_reply(cur, prior, row, candidate, attempt):
    response, _ = _verified_reply_with_version(cur, prior, row, candidate, attempt)
    return response


def _verified_prompt(prior, row, candidate, attempt):
    """Bind the stored reply to its source, revision and exact dispatched prompt."""
    checkpoint = prior["checkpoint"]
    profile = prior["rewrite_profile_version"]
    source = row["normalized_source_document"]
    revision = candidate["canonical_article_revision_id"]
    metadata = candidate["model_metadata"]
    if (any(candidate[field] != prior[field] for field in (
            "canonical_article_id", "source_revision_id", "transformation_key",
            "rewrite_profile_version", "normalization_version",
        ))
            or candidate["published_at"] is not None or checkpoint.get("candidate_revision_id") != str(revision)
            or candidate["normalized_source_document"] != source or checkpoint.get("normalized_document") != source
            or candidate["normalized_source_hash"] != row["normalized_source_hash"]
            or checkpoint.get("normalized_hash") != row["normalized_source_hash"]
            or candidate["rewrite_result_hash"] != digest_json(candidate["canonical_document"])
            or candidate["validation_hash"] != digest_json(candidate["validation_report"])
            or attempt["canonical_article_revision_id"] != revision
            or attempt["attempt_number"] != 1 or not 1 <= attempt["lease_token"] <= prior["lease_token"]
            or attempt["profile_version"] != profile
            or attempt["model"] != OPENAI_MODEL or attempt["provider"] != "openai"
            or any(metadata.get(key) != attempt[key] for key in ("model", "provider", "profile_version", "prompt_hash"))
            or attempt["input_hash"] != row["normalized_source_hash"]
            or attempt["dispatched_at"] is None or attempt["completed_at"] is None
            or attempt["completed_at"] < attempt["dispatched_at"] or not isinstance(attempt["response"], dict)
            or attempt["response_hash"] != digest_json(attempt["response"])):
        raise ValueError(_UNAVAILABLE)
    context = rewrite_prompt_context(profile, checkpoint, None)
    version = auto._auto_prompt_version(
        source, context=context, profile_version=profile, prompt_hash=attempt["prompt_hash"],
    )
    if version is None:
        raise ValueError(_UNAVAILABLE)
    return context, version


def _verified_reply_with_version(cur, prior, row, candidate, attempt):
    profile = prior["rewrite_profile_version"]
    if profile in _WORDING_PROFILES and (
        prior["status"] != "needs_review" or prior["error_code"] != WORDING_LOW
        or prior["phase"] != "publishing" or prior["checkpoint"].get("rewrite_error_code")
        or prior["next_attempt_at"] is not None
        or attempt["status"] != "succeeded" or attempt["error_code"] is not None
    ):
        raise ValueError(_UNAVAILABLE)
    context, version = _verified_prompt(prior, row, candidate, attempt)
    source = row["normalized_source_document"]
    try:
        response = resolve_rewrite_response(source, attempt["response"], profile, context)
    except ValueError as error:
        if (not context.get("publication_scope") or prior["error_code"] != "REWRITE_UNCHANGED"
                or str(error) != prior["error_code"]):
            raise ValueError(_UNAVAILABLE) from None
        _verify_failed_candidate(prior, candidate, attempt)
        # Strict selection rejected the original placeholder and all its alternatives.
        # Keep successful choices for planning only. The next reply must pass strict selection.
        patch = context["publication_patch"]
        draft, invalid = held_draft._select_patch(
            source, attempt["response"], patch, published_labels=context["link_labels"],
            publication_scope=True, localize=True, pooled=context.get("pooled", False),
        )
        if not invalid or not invalid.issubset(patch["targets"]):
            raise ValueError(_UNAVAILABLE)
        return draft, version
    if attempt["status"] == "succeeded" and attempt["error_code"] is None:
        _verify_held_candidate(cur, prior, candidate, row["link_labels"], response, version)
    else:
        _verify_failed_candidate(prior, candidate, attempt)
        _verify_failed_render(source, response, version, prior["error_code"])
    return response, version


def _plan(row, response, *, pooled=False):
    source = row["normalized_source_document"]
    labels = row["link_labels"]
    blocks = row["canonical_document"]["blocks"]
    if (len(blocks) != len(source["blocks"]) + 1 or not blocks[0]["block_id"].startswith("full-prose:introduction:")
            or any(old["block_id"] != current["block_id"] for old, current in zip(source["blocks"], blocks[1:]))):
        raise ValueError(_UNAVAILABLE)
    introduction = blocks[0]["text"]
    auto.check_automatic_introduction(source, introduction)
    served = {"blocks": blocks[1:]}
    plan = held_draft._plan(source, labels, draft=response)
    rows = response.get("replacements")
    if not isinstance(rows, list) or len(rows) != len(plan["slots"]):
        raise ValueError(_UNAVAILABLE)
    options = {}
    for slot, choice in zip(plan["slots"], rows, strict=True):
        path = slot["path"]
        if (not isinstance(choice, dict) or choice.get("path") != path or choice.get("block_id") != slot["block_id"]
                or not isinstance(choice.get("text"), str)):
            raise ValueError(_UNAVAILABLE)
        if held_draft._editable(slot):
            options[path] = [full._get(served, path), choice["text"]]
    draft, invalid = held_draft._select(
        source, plan, introduction, options, localize=True, publication_scope=True, pooled=pooled,
    )
    overlap = wording_correction_paths(source, draft["replacements"], retained_labels=labels)
    targets = [path for path in options if path in invalid or path in overlap]
    if not targets:
        raise ValueError("PUBLISHED_CORRECTION_NO_TARGETS")
    return {"draft": draft, "targets": targets}


def correction_evidence(cur, prior, row, *, pooled=False):
    """Reconstruct the same passages at preview, admission, dispatch and publication."""
    if (prior["status"] not in ("needs_review", "dead_letter") or prior["retryable"]
            or prior["retry_count"] != 1 or prior["lease_owner"] is not None):
        raise ValueError(_UNAVAILABLE)
    rounds = cur.execute("""SELECT * FROM canonical_article_rewrite_attempts
        WHERE source_fetch_job_id=%s LIMIT 2""", (prior["source_fetch_job_id"],)).fetchall()
    candidate = cur.execute("SELECT * FROM canonical_article_revisions WHERE transformation_key=%s",
                            (prior["transformation_key"],)).fetchone()
    if len(rounds) != 1 or not candidate:
        raise ValueError(_UNAVAILABLE)
    response = _verified_reply(cur, prior, row, candidate, rounds[0])
    if prior["rewrite_profile_version"] == PUBLISHED_EDIT_PROFILE:
        from .phrase_edit import feedback_plan

        patch = feedback_plan(
            row["normalized_source_document"], response, rounds[0]["response"],
            prior["checkpoint"]["source_bound_rewrite"], labels=row["link_labels"],
        )
    elif prior["rewrite_profile_version"] == PUBLISHED_CORRECTION_PROFILE:
        from .phrase_edit import edit_plan

        patch = edit_plan(cur, prior, response, rounds[0]["response"], labels=row["link_labels"])
    else:
        patch = _plan(row, response, pooled=pooled)
    return {
        "correction_evidence_hash": digest_json([
            prior["status"], prior["error_code"], prior["checkpoint"], store._correction_round_bindings(rounds),
            candidate["rewrite_result_hash"], candidate["validation_hash"],
        ]),
        "publication_patch": patch,
    }
