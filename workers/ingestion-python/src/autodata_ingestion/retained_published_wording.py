"""Repair a held correction or feedback draft while its previous Workshop publication is still serving."""

from dataclasses import dataclass, replace

from . import article_lifecycle_store as store
from . import published_rewrite
from .article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, PUBLISHED_CORRECTION_PROFILE, PUBLISHED_FEEDBACK_PROFILE,
    RETAINED_DIAGNOSTIC_WORDING_REPAIR_PROFILE, RETAINED_PUBLISHED_WORDING_PROFILE as PROFILE,
    RETAINED_SERVICE_WORDING_FOLLOW_UP_PROFILE, RETAINED_SERVICE_WORDING_REPAIR_PROFILE,
    RETAINED_SHORT_ACTION_REPAIR_PROFILE, RETAINED_TOOL_LABEL_REPAIR_PROFILE, SOURCE_BOUND_CORRECTION_PROFILE,
    digest_json,
)
from .retained_component_recast import _Repair, _recover, _resolve, _verified_draft
from .retained_held_patch import _apply_wording_edits, _check_recovered_document
from .retained_note_label_repair import _Plan, _validate_restored_reply
from .workshop_quality import assess_workshop_revision


METHOD = "retained-published-wording-v1"
CHECKPOINT = "published_wording_repair"
_INVALID = "PUBLISHED_WORDING_INVALID"
_STALE = "PUBLISHED_WORDING_STALE"


@dataclass(frozen=True, kw_only=True)
class _WordingPlan(_Plan):
    publication: dict


def _rebuild(cur, article, prior, *, lock, wording_edits, replay=False):
    repair = _WORDING
    if prior and prior["rewrite_profile_version"] == PUBLISHED_CORRECTION_PROFILE:
        marker = prior["checkpoint"].get("source_bound_rewrite")
        if not isinstance(marker, dict) or marker.get("draft_format") != "published-passages-v2":
            raise ValueError(_INVALID)
        repair = _CORRECTION
    captured, publication, delivery, candidate, attempt, saved, version = _verified_draft(
        cur, article, prior, lock=lock, replay=replay, repair=repair,
    )
    source = candidate["normalized_source_document"]
    labels = publication["link_labels"]
    published_id = publication["canonical_article_revision_id"]
    quality = assess_workshop_revision(source, publication["canonical_document"], published_id, retained_labels=labels)
    if quality["new_phrases"] * 100 >= quality["minimum"] * quality["phrases"]:
        raise ValueError(_INVALID)

    reply, paths = _apply_wording_edits(source, saved, wording_edits, retained_labels=labels, invalid=_INVALID)
    changed = {row["path"]: row["text"] for row in saved["replacements"] if row["path"] in wording_edits}
    document, validation, reply, _ = _validate_restored_reply(
        source, candidate["canonical_document"], reply, changed, _INVALID,
        prompt_version=version, profile_version=repair.draft_profile,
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
