"""Repair a held or failed draft while its previous Workshop publication is still serving."""

from dataclasses import dataclass, replace

from . import article_lifecycle_store as store
from . import held_draft, procedure_rewrite_auto as auto, published_rewrite
from .article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, PUBLISHED_CORRECTION_PROFILE, PUBLISHED_EDIT_PROFILE,
    PUBLISHED_FEEDBACK_PROFILE, PUBLISHED_PASSAGE_FORMAT,
    RETAINED_DIAGNOSTIC_WORDING_REPAIR_PROFILE, RETAINED_PUBLISHED_WORDING_PROFILE as PROFILE,
    RETAINED_SERVICE_WORDING_FOLLOW_UP_PROFILE, RETAINED_SERVICE_WORDING_REPAIR_PROFILE,
    RETAINED_SHORT_ACTION_REPAIR_PROFILE, RETAINED_TOOL_LABEL_REPAIR_PROFILE, SOURCE_BOUND_CORRECTION_PROFILE,
    digest_json,
)
from .procedure_rewrite import resolve_rewrite_response
from .published_correction import _verified_prompt, _verify_failed_candidate
from .retained_component_recast import _Repair, _draft_evidence, _recover, _resolve, _verified_draft
from .retained_held_patch import _apply_wording_edits, _check_recovered_document
from .retained_note_label_repair import _Plan, _validate_restored_reply
from .workshop_quality import assess_workshop_revision


METHOD = "retained-published-wording-v1"
CHECKPOINT = "published_wording_repair"
_INVALID = "PUBLISHED_WORDING_INVALID"
_STALE = "PUBLISHED_WORDING_STALE"
_FAILED_DRAFTS = {
    PUBLISHED_CORRECTION_PROFILE: ("REWRITE_UNCHANGED", RETAINED_SERVICE_WORDING_REPAIR_PROFILE),
    PUBLISHED_EDIT_PROFILE: ("REWRITE_CORRECTION_RESPONSE_INVALID", SOURCE_BOUND_CORRECTION_PROFILE),
}


@dataclass(frozen=True, kw_only=True)
class _WordingPlan(_Plan):
    publication: dict


def _failed_selection(source, response, profile, context):
    """Reproduce the failed selection and identify the passages that still need replacements."""
    if (profile not in _FAILED_DRAFTS or not isinstance(response, dict)
            or not context.get("publication_scope") or not context.get("pooled")):
        raise ValueError(_INVALID)
    try:
        resolve_rewrite_response(source, response, profile, context)
    except ValueError as error:
        if str(error) != _FAILED_DRAFTS[profile][0]:
            raise ValueError(_INVALID) from error
    else:
        raise ValueError(_INVALID)

    patch = context["publication_patch"]
    if profile == PUBLISHED_EDIT_PROFILE:
        # Missing ordinals give no way to associate any alternative with a passage.
        # Keep only the selection already verified through the preceding correction.
        rows = response.get("rewrites")
        if (set(response) != {"rewrites"} or not isinstance(rows, list) or len(rows) != len(patch["targets"])
                or any(not isinstance(row, dict) or set(row) != {"candidates"}
                       or not isinstance(row["candidates"], list) or len(row["candidates"]) != 3
                       or not all(isinstance(text, str) and text.strip() for text in row["candidates"])
                       for row in rows)):
            raise ValueError(_INVALID)
        return patch["draft"], set()

    draft, rejected = held_draft._select_patch(
        source, response, patch, published_labels=context["link_labels"],
        publication_scope=True, localize=True, pooled=True,
    )
    if not rejected or not rejected.issubset(patch["targets"]):
        raise ValueError(_INVALID)
    return draft, rejected


def _failed_draft(cur, article, prior, *, lock, replay):
    checkpoint = prior["checkpoint"]
    marker = checkpoint.get("source_bound_rewrite")
    profile = prior["rewrite_profile_version"]
    error_code, published_profile = _FAILED_DRAFTS.get(profile, (None, None))
    if (not error_code or prior["error_code"] != error_code
            or not isinstance(marker, dict) or marker.get("draft_format") != PUBLISHED_PASSAGE_FORMAT
            or prior["lease_token"] != 1 or checkpoint.get("validation_hash") is not None
            or checkpoint.get("workshop_quality") is not None):
        raise ValueError(_INVALID)
    repair = replace(_WORDING, draft_profile=profile, prior_profiles=(published_profile,))
    captured, publication, delivery, candidate, attempt = _draft_evidence(
        cur, article, prior, lock=lock, replay=replay, repair=repair,
    )
    _verify_failed_candidate(prior, candidate, attempt)
    context, version = _verified_prompt(prior, publication, candidate, attempt)
    metadata = {key: attempt[key] for key in ("model", "provider", "profile_version", "prompt_hash")}
    if (attempt["source_fetch_job_id"] != prior["source_fetch_job_id"]
            or candidate["model_metadata"] != {**metadata, "prompt_version": version}
            or candidate["rewrite_result_hash"] != candidate["normalized_source_hash"]):
        raise ValueError(_INVALID)
    saved, rejected = _failed_selection(candidate["normalized_source_document"], attempt["response"], profile, context)
    return captured, publication, delivery, candidate, attempt, saved, version, rejected


def _rebuild(cur, article, prior, *, lock, wording_edits, replay=False):
    if not prior:
        raise ValueError(_INVALID)
    profile = prior["rewrite_profile_version"]
    failed = prior["status"] == "dead_letter"
    if failed:
        captured, publication, delivery, candidate, attempt, saved, version, rejected = _failed_draft(
            cur, article, prior, lock=lock, replay=replay,
        )
    else:
        repair = _WORDING
        if profile == PUBLISHED_CORRECTION_PROFILE:
            marker = prior["checkpoint"].get("source_bound_rewrite")
            if not isinstance(marker, dict) or marker.get("draft_format") != "published-passages-v2":
                raise ValueError(_INVALID)
            repair = _CORRECTION
        captured, publication, delivery, candidate, attempt, saved, version = _verified_draft(
            cur, article, prior, lock=lock, replay=replay, repair=repair,
        )
        rejected = set()
    source = candidate["normalized_source_document"]
    labels = publication["link_labels"]
    published_id = publication["canonical_article_revision_id"]
    quality = assess_workshop_revision(source, publication["canonical_document"], published_id, retained_labels=labels)
    if quality["new_phrases"] * 100 >= quality["minimum"] * quality["phrases"]:
        raise ValueError(_INVALID)

    reply, paths = _apply_wording_edits(
        source, saved, wording_edits, rejected=rejected, retained_labels=labels, invalid=_INVALID,
    )
    options = {"prompt_version": version, "profile_version": profile}
    if failed:
        # The building candidate contains only the original source. The edits above
        # bind every changed row to the recovered selection before rendering it.
        document = auto.render_auto(source, reply, **options)
        validation = auto.validate_auto(source, document, response=reply, **options)
        if not validation.passed:
            raise ValueError(_INVALID)
    else:
        changed = {row["path"]: row["text"] for row in saved["replacements"] if row["path"] in wording_edits}
        document, validation, reply, _ = _validate_restored_reply(
            source, candidate["canonical_document"], reply, changed, _INVALID, **options,
        )
    published_rewrite._check_links(publication, document)
    revision_id = candidate["canonical_article_revision_id"]
    quality = _check_recovered_document(source, document, validation, version, revision_id, retained_labels=labels)
    evidence = {
        "prior_job_id": str(prior["source_fetch_job_id"]), "prior_revision_id": str(revision_id),
        "prior_document_hash": candidate["rewrite_result_hash"], "prior_validation_hash": candidate["validation_hash"],
        "prior_checkpoint_hash": digest_json(prior["checkpoint"]),
        "published_revision_id": str(published_id), "published_document_hash": publication["rewrite_result_hash"],
        "published_delivery": delivery, "published_links_hash": digest_json([publication["links"], publication["inline"]]),
        "descriptor_snapshot_id": str(article["descriptor_source_snapshot_id"]),
        "source_observation_id": str(captured["source_observation_id"]), "archived_input_hash": attempt["input_hash"],
        "archived_attempt": store._correction_round_bindings([attempt])[0], "guard_version": version,
        "wording_edits": wording_edits, "paths": paths, "new_model_dispatches": 0,
        "repaired_document_hash": digest_json(document), "repaired_response_hash": digest_json(reply),
        "quality": {key: quality[key] for key in ("minimum", "new_phrases", "phrases", "formatted", "blocks")},
    }
    if failed:
        evidence.update(prior_error_code=prior["error_code"], prior_draft_hash=digest_json(saved),
                        rejected_paths=sorted(rejected))
    key = published_rewrite._key(article, captured, PROFILE)
    return _WordingPlan(source, document, validation, evidence, key, attempt, reply, publication=publication)


_WORDING = _Repair(
    PROFILE, METHOD, CHECKPOINT, _INVALID, _STALE, PUBLISHED_FEEDBACK_PROFILE,
    (AUTOMATIC_REWRITE_PROFILE, SOURCE_BOUND_CORRECTION_PROFILE, RETAINED_SERVICE_WORDING_REPAIR_PROFILE,
     RETAINED_SHORT_ACTION_REPAIR_PROFILE, RETAINED_DIAGNOSTIC_WORDING_REPAIR_PROFILE, RETAINED_TOOL_LABEL_REPAIR_PROFILE),
    _rebuild,
)
_CORRECTION = replace(
    _WORDING, draft_profile=PUBLISHED_CORRECTION_PROFILE,
    prior_profiles=(SOURCE_BOUND_CORRECTION_PROFILE, RETAINED_SERVICE_WORDING_FOLLOW_UP_PROFILE),
)


def verify_transferred_links(cur, publication, candidate):
    """Verify the exact block and inline target bindings on the successor revision."""
    successor = {**candidate, "body_sha256": publication["body_sha256"]}
    published_rewrite._bind_links(cur, successor)
    if successor["links"] != publication["links"] or successor["inline"] != publication["inline"]:
        raise ValueError(_INVALID)


def resolve_published_wording(cur, job, article, candidate, *, publishing=False):
    plan = _resolve(cur, job, article, candidate, publishing=publishing, repair=_WORDING)
    if not publishing:
        verify_transferred_links(cur, plan.publication, candidate)
    return plan


def recover_published_wording(repo, canonical_article_id, *, expected_job_id, expected_source_revision_id,
                              expected_published_revision_id, wording_edits, actor, reason, expected_repaired_hash=None,
                              apply=False, hooks=None):
    """Preview or atomically publish the pinned selection with audited wording edits."""
    return _recover(
        repo, canonical_article_id, expected_job_id=expected_job_id, expected_source_revision_id=expected_source_revision_id,
        expected_published_revision_id=expected_published_revision_id, actor=actor, reason=reason, apply=apply,
        expected_repaired_hash=expected_repaired_hash, hooks=hooks, repair=_WORDING, wording_edits=wording_edits,
    )
