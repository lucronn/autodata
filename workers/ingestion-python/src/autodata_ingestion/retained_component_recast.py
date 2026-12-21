"""Verify retained publication drafts and publish an exact pump recast."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import UUID

from . import article_lifecycle_store as store
from . import held_draft, published_rewrite
from . import procedure_rewrite_auto as auto
from .article_document import project_ordered_document
from .article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, PUBLISHED_EDIT_PROFILE, RETAINED_COMPONENT_RECAST_PROFILE as PROFILE,
    RETAINED_SHORT_ACTION_REPAIR_PROFILE, SOURCE_BOUND_CORRECTION_PROFILE, digest_json,
)
from .procedure_normalize import normalize_captured_document
from .published_correction import _verified_reply_with_version
from .retained_held_patch import _archived_held_parent, _check_recovered_document
from .retained_note_label_repair import (
    _Plan, _publish_archived_reply_repair, _source_evidence, _validate_restored_reply,
)
from .retained_procedure_repair import _valid_audit
from .source_job_persistence import _cursor, source_bound_rewrite_source_allowed, transform_owner_matches
from .source_revision_reprojection import _require_no_active_normal_job
from .workshop_quality import WORDING_LOW


METHOD = "retained-component-recast-v1"
CHECKPOINT = "component_recast"
_INVALID = "COMPONENT_RECAST_INVALID"
_STALE = "COMPONENT_RECAST_STALE"


@dataclass(frozen=True)
class _Repair:
    profile: str
    method: str
    checkpoint: str
    invalid: str
    stale: str
    draft_profile: str
    prior_profiles: tuple[str, ...]
    rebuild: Callable


def _recast(source, document, saved):
    """Both the obsolete text and its successor must be exact source-derived prescriptions."""
    old = held_draft._plan(source, {}, draft=saved)
    current = held_draft._plan(source, {})
    version = current["prompt_version"]
    if old["prompt_version"] not in auto._PUMP_ACTION_VERSIONS or version != auto._PUMP_ACTION_VERSIONS[old["prompt_version"]]:
        raise ValueError(_INVALID)
    reply = deepcopy(saved)
    changed = {}
    for before, after, row in zip(old["slots"], current["slots"], reply["replacements"], strict=True):
        if before == after:
            continue
        original = before["text"]
        if (not auto._REMOVE_BOLTS_AND_PUMP_PARTS.fullmatch(original)
                or before.get("required_text") != auto.recast_component_action(original, pump_actions=False)
                or after != {**before, "required_text": auto.recast_component_action(original)}
                or row != held_draft._row(before, before["required_text"])):
            raise ValueError(_INVALID)
        changed[row["path"]] = row["text"]
        row["text"] = after["required_text"]
    if len(changed) != 1:
        raise ValueError(_INVALID)
    restored = _validate_restored_reply(
        source, document, reply, changed, _INVALID, prompt_version=version, profile_version=PUBLISHED_EDIT_PROFILE,
    )
    return (*restored, old["prompt_version"], version)


def _publication(cur, article, prior, captured, *, lock, replay, repair):
    """Recheck the original delivery even after the repair owns the current pointer."""
    from .published_media_publication import _publication_evidence_for_revision

    marker = prior["checkpoint"].get("source_bound_rewrite")
    if not isinstance(marker, dict) or marker.get("prior_rewrite_profile") not in repair.prior_profiles:
        raise ValueError(repair.invalid)
    try:
        delivered_id = UUID(marker["prior_job_id"])
        revision_id = UUID(marker["prior_canonical_revision_id"])
    except (KeyError, AttributeError, TypeError, ValueError):
        raise ValueError(repair.invalid) from None
    profile = marker["prior_rewrite_profile"]
    owner = {
        **article, "current_job_id": delivered_id, "current_canonical_revision_id": revision_id,
        "target_rewrite_profile_version": profile, "request_generation": prior["request_generation"],
    }
    if not transform_owner_matches(owner, prior):
        raise ValueError(repair.stale)
    binding = SimpleNamespace(
        source_revision_id=prior["source_revision_id"],
        context=SimpleNamespace(vehicle=captured["captured_context"]["vehicle"]),
    )
    row, review, decision, attempt, _, _, _ = _publication_evidence_for_revision(
        cur, owner, binding, revision_id, fixture_mode=False, lock=lock, expected_profile=profile,
    )
    delivered = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (delivered_id,)).fetchone()
    if (not delivered or delivered["status"] != "completed" or delivered["phase"] != "completed"
            or delivered["job_kind"] != "article" or delivered["retryable"]
            or delivered["request_generation"] > marker["prior_generation"]
            or delivered["transformation_key"] != row["transformation_key"]
            or delivered["rewrite_profile_version"] != profile or delivered["source_revision_id"] != binding.source_revision_id
            or delivered["canonical_article_id"] != article["canonical_article_id"]
            or delivered["canonical_vehicle_id"] != article["vehicle_id"]
            or any(delivered[key] != article[key] for key in ("provider_slug", "source_vehicle_ref", "source_article_ref"))
            or row["transformation_key"] != published_rewrite._key(owner, captured, profile)
            or review or decision != "UNREVIEWED" or (not attempt and profile != SOURCE_BOUND_CORRECTION_PROFILE)
            or normalize_captured_document(captured) != row["normalized_source_document"]):
        raise ValueError(repair.invalid)
    if profile == SOURCE_BOUND_CORRECTION_PROFILE:
        # A v3 delivery can comprise multiple rounds or a verified server correction.
        # Bind the complete metadata verified by the correction replay above.
        delivery = {"correction_hash": digest_json(row["model_metadata"])}
    else:
        delivery = store._correction_round_bindings([attempt])[0]
    if replay:
        # The current view now belongs to the recovery. Recreate the exact
        # source, observation and link binding of the former publication.
        observation = (captured["source_observation_id"], captured["source_fetch_job_id"], captured["request_generation"])
        if not source_bound_rewrite_source_allowed(
            cur, owner, binding.source_revision_id, predecessor_observation=observation,
            require_current_observation_scope=True,
        ):
            raise ValueError(repair.stale)
        row.update(source_observation_id=captured["source_observation_id"],
                   source_fingerprint=captured["source_fingerprint"], projection_version=captured["projection_version"],
                   body_sha256=captured["resource_manifest"][0]["sha256"])
        published_rewrite._bind_links(cur, row)
        published_rewrite._require_publication_binding(cur, prior, owner, row)
    else:
        row = published_rewrite.require_published_rewrite_rights(cur, prior, article)
    if (row["source_observation_id"] != captured["source_observation_id"]
            or repair is _COMPONENT and (row["links"] or row["inline"])):
        raise ValueError(repair.invalid)
    return row, delivery


def _draft_evidence(cur, article, prior, *, lock, replay, repair):
    """Load the bound publication, its proposed successor and the sole archived attempt."""
    if (not prior or prior["rewrite_profile_version"] != repair.draft_profile
            or prior["retryable"] or prior["retry_count"] != 1 or prior["lease_owner"] is not None
            or prior["lease_expires_at"] is not None or prior["next_attempt_at"] is not None
            or prior["source_revision_id"] != article["current_source_revision_id"]):
        raise ValueError(repair.invalid)
    descriptor = article["descriptor_source_snapshot_id"]
    captured = _source_evidence(cur, article, prior["source_revision_id"], descriptor, lock=lock)
    publication, delivery = _publication(cur, article, prior, captured, lock=lock, replay=replay, repair=repair)
    suffix = " FOR UPDATE" if lock else ""
    candidate = cur.execute("SELECT * FROM canonical_article_revisions WHERE transformation_key=%s" + suffix,
                            (prior["transformation_key"],)).fetchone()
    rounds = cur.execute("SELECT * FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s" + suffix,
                         (prior["source_fetch_job_id"],)).fetchall()
    if (not candidate or len(rounds) != 1 or candidate["review_status"] != "UNREVIEWED"
            or store._latest_content_review(cur, candidate) or candidate["model_metadata"].get("transformation_method")
            or project_ordered_document(candidate["canonical_document"]) != {
                "body": candidate["canonical_body"], "steps": candidate["canonical_steps"],
                "images": candidate["canonical_images"],
            }):
        raise ValueError(repair.invalid)
    return captured, publication, delivery, candidate, rounds[0]


def _verified_draft(cur, article, prior, *, lock, replay, repair):
    if not prior or prior["status"] != "needs_review" or prior["error_code"] != WORDING_LOW:
        raise ValueError(repair.invalid)
    captured, publication, delivery, candidate, attempt = _draft_evidence(
        cur, article, prior, lock=lock, replay=replay, repair=repair,
    )
    saved, version = _verified_reply_with_version(cur, prior, publication, candidate, attempt)
    return captured, publication, delivery, candidate, attempt, saved, version


def _rebuild(cur, article, prior, *, lock, replay=False):
    captured, publication, delivery, candidate, attempt, saved, _ = _verified_draft(
        cur, article, prior, lock=lock, replay=replay, repair=_COMPONENT,
    )
    descriptor = article["descriptor_source_snapshot_id"]
    source = candidate["normalized_source_document"]
    document, validation, reply, paths, previous, version = _recast(source, candidate["canonical_document"], saved)
    revision_id = candidate["canonical_article_revision_id"]
    quality = _check_recovered_document(source, document, validation, version, revision_id)
    evidence = {
        "prior_job_id": str(prior["source_fetch_job_id"]), "prior_revision_id": str(revision_id),
        "published_revision_id": str(publication["canonical_article_revision_id"]),
        "published_document_hash": publication["rewrite_result_hash"], "published_attempt": delivery,
        "descriptor_snapshot_id": str(descriptor), "source_observation_id": str(captured["source_observation_id"]),
        "prior_document_hash": candidate["rewrite_result_hash"], "prior_validation_hash": candidate["validation_hash"],
        "prior_checkpoint_hash": digest_json(prior["checkpoint"]), "prior_guard_version": previous,
        "archived_attempt": store._correction_round_bindings([attempt])[0], "archived_input_hash": attempt["input_hash"],
        "guard_version": version, "paths": paths, "new_model_dispatches": 0,
        "repaired_document_hash": digest_json(document), "repaired_response_hash": digest_json(reply),
        "quality": {key: quality[key] for key in ("minimum", "new_phrases", "phrases", "formatted", "blocks")},
    }
    return _Plan(source, document, validation, evidence, published_rewrite._key(article, captured, PROFILE), attempt, reply)


_COMPONENT = _Repair(
    PROFILE, METHOD, CHECKPOINT, _INVALID, _STALE, PUBLISHED_EDIT_PROFILE,
    (AUTOMATIC_REWRITE_PROFILE, RETAINED_SHORT_ACTION_REPAIR_PROFILE), _rebuild,
)


def resolve_component_recast(cur, job, article, candidate, *, publishing=False):
    return _resolve(cur, job, article, candidate, publishing=publishing, repair=_COMPONENT)


def _resolve(cur, job, article, candidate, *, publishing, repair):
    """Rebuild the checked draft from historical evidence, including the original publication."""
    prior, evidence = _archived_held_parent(
        cur, job, candidate, profile=repair.profile, method=repair.method,
        checkpoint=repair.checkpoint, invalid=repair.invalid,
    )
    if publishing and (not transform_owner_matches(article, job)
                       or str(article["current_canonical_revision_id"]) != evidence.get("published_revision_id")):
        raise ValueError(repair.stale)
    options = {} if repair is _COMPONENT else {"wording_edits": evidence.get("wording_edits")}
    plan = repair.rebuild(cur, article, prior, lock=publishing, replay=True, **options)
    if (plan.evidence != evidence or job["request_generation"] != prior["request_generation"] + 1
            or job["transformation_key"] != plan.key or job["source_revision_id"] != prior["source_revision_id"]
            or job["canonical_article_id"] != prior["canonical_article_id"]
            or candidate["normalized_source_document"] != plan.source or candidate["canonical_document"] != plan.document):
        raise ValueError(repair.invalid)
    return plan


def recover_component_recast(repo, canonical_article_id, *, expected_job_id, expected_source_revision_id,
                             expected_published_revision_id, actor, reason, expected_repaired_hash=None,
                             apply=False, hooks=None):
    """Preview or atomically publish the pinned result of one held Terra edit."""
    return _recover(
        repo, canonical_article_id, expected_job_id=expected_job_id, expected_source_revision_id=expected_source_revision_id,
        expected_published_revision_id=expected_published_revision_id, actor=actor, reason=reason, apply=apply,
        expected_repaired_hash=expected_repaired_hash, hooks=hooks, repair=_COMPONENT,
    )


def _recover(repo, canonical_article_id, *, expected_job_id, expected_source_revision_id,
             expected_published_revision_id, actor, reason, expected_repaired_hash, apply, hooks, repair, **options):
    if not _valid_audit(actor, reason) or (apply and not expected_repaired_hash):
        raise ValueError(repair.invalid)
    try:
        article_id, job_id, source_id, revision_id = (UUID(str(value)) for value in (
            canonical_article_id, expected_job_id, expected_source_revision_id, expected_published_revision_id,
        ))
    except ValueError as error:
        raise ValueError(repair.invalid) from error
    with repo.connect() as conn, _cursor(conn) as cur:
        if not apply:
            cur.execute("SET TRANSACTION READ ONLY")
        lock = " FOR UPDATE" if apply else ""
        prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s" + lock, (job_id,)).fetchone()
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s" + lock,
                              (article_id,)).fetchone()
        if (not prior or not article or article["current_source_revision_id"] != source_id
                or article["current_canonical_revision_id"] != revision_id or not transform_owner_matches(article, prior)):
            raise ValueError(repair.stale)
        _require_no_active_normal_job(cur, article_id)
        plan = repair.rebuild(cur, article, prior, lock=apply, **options)
        output = plan.evidence["repaired_document_hash"]
        if expected_repaired_hash is not None and output != expected_repaired_hash:
            raise ValueError(repair.invalid)
        if cur.execute("SELECT 1 FROM source_fetch_jobs WHERE transformation_key=%s", (plan.key,)).fetchone():
            raise ValueError(repair.stale)
        revision = None
        if apply:
            revision = _publish_archived_reply_repair(
                cur, article, plan, profile=repair.profile, method=repair.method, checkpoint=repair.checkpoint,
                actor=actor, reason=reason, hooks=hooks,
            )
        return {"repaired_document_hash": output, "revision_id": str(revision) if revision else None,
                "paths": plan.evidence["paths"], "quality": plan.evidence["quality"], "new_model_dispatches": 0}
