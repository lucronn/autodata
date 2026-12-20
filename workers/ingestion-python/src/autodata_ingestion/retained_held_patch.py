"""Re-select prior, proven wording for a held patch that lost authored procedure scope."""

from uuid import UUID

from . import article_lifecycle_store as store
from . import procedure_rewrite_auto as auto
from .article_document import project_ordered_document
from .article_lifecycle_types import HELD_PATCH_PROFILE, RETAINED_HELD_PATCH_PROFILE as PROFILE, digest_json
from .authored_procedure_scope import require_authored_passage_scope, require_authored_procedure_scope
from .held_draft import resolve_patch
from .held_rewrite import _key, _verify_held_binding
from .openai_terra import OPENAI_MODEL
from .procedure_normalize import normalize_captured_document
from .procedure_rewrite_full import _get
from .retained_note_label_repair import _Plan, _publish_archived_reply_repair, _source_evidence
from .retained_procedure_repair import _valid_audit
from .source_job_persistence import ACTIVE, _cursor, transform_owner_matches
from .workshop_quality import require_workshop_revision


METHOD = "retained-held-patch-scope-v1"
CHECKPOINT = "held_patch_recovery"
_INVALID = "HELD_PATCH_RECOVERY_INVALID"
_STALE = "HELD_PATCH_RECOVERY_STALE"
_CLAUSE = "REWRITE_CLAUSE_MUTATION"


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


def _verify_failure(cur, prior, candidate, attempt):
    checkpoint = prior["checkpoint"]
    revision = candidate["canonical_article_revision_id"]
    if (any(candidate[field] != prior[field] for field in (
                "canonical_article_id", "source_revision_id", "transformation_key",
                "normalization_version", "rewrite_profile_version",
            ))
            or candidate["status"] != "validated" or candidate["published_at"] is not None
            or candidate["review_status"] != "UNREVIEWED" or store._latest_content_review(cur, candidate)
            or checkpoint.get("candidate_revision_id") != str(revision)
            or checkpoint.get("validation_hash") != candidate["validation_hash"]
            or checkpoint.get("rewrite_error_code") or checkpoint.get("workshop_quality") is not None
            or candidate["rewrite_result_hash"] != digest_json(candidate["canonical_document"])
            or candidate["validation_hash"] != digest_json(candidate["validation_report"])
            or candidate["model_metadata"].get("transformation_method") is not None
            or attempt["source_fetch_job_id"] != prior["source_fetch_job_id"]
            or attempt["profile_version"] != HELD_PATCH_PROFILE
            or attempt["canonical_article_revision_id"] != revision or attempt["attempt_number"] != 1
            or not 1 <= attempt["lease_token"] <= prior["lease_token"]
            or attempt["status"] != "succeeded" or attempt["error_code"] is not None
            or attempt["model"] != OPENAI_MODEL or attempt["provider"] != "openai"
            or attempt["dispatched_at"] is None or attempt["completed_at"] is None
            or attempt["completed_at"] < attempt["dispatched_at"]):
        raise ValueError(_INVALID)
    validation = store.automatic_candidate_validation(cur, prior, candidate, require_current=True)
    source = candidate["normalized_source_document"]
    document = candidate["canonical_document"]
    if (not validation.passed or validation.report != candidate["validation_report"]
            or project_ordered_document(document) != {
                "body": candidate["canonical_body"], "steps": candidate["canonical_steps"],
                "images": candidate["canonical_images"],
            }):
        raise ValueError(_INVALID)
    try:
        require_authored_procedure_scope(source, document, rewritten_paths=validation.report["changed_prose_slots"])
    except ValueError as error:
        if str(error) == _CLAUSE:
            return
    raise ValueError(_INVALID)


def _rebuild(cur, article, prior, *, lock):
    if (not prior or prior["rewrite_profile_version"] != HELD_PATCH_PROFILE
            or prior["status"] != "dead_letter" or prior["phase"] != "publishing" or prior["error_code"] != _CLAUSE
            or prior["job_kind"] != "article" or prior["retryable"] or prior["retry_count"] != 1
            or prior["lease_owner"] is not None or prior["next_attempt_at"] is not None
            or prior["source_revision_id"] != article["current_source_revision_id"]
            or prior["canonical_article_id"] != article["canonical_article_id"]
            or prior["canonical_vehicle_id"] != article["vehicle_id"] or prior["provider_slug"] != article["provider_slug"]
            or prior["source_vehicle_ref"] != article["source_vehicle_ref"]
            or prior["source_article_ref"] != article["source_article_ref"]
            or prior["normalization_version"] != article["target_normalization_version"]):
        raise ValueError(_INVALID)
    try:
        _verify_held_binding(cur, prior, article)
    except ValueError as error:
        raise ValueError(_INVALID) from error
    marker = prior["checkpoint"]["source_bound_rewrite"]
    if "draft_format" in marker:
        raise ValueError(_INVALID)
    descriptor = article["descriptor_source_snapshot_id"]
    captured = _source_evidence(cur, article, prior["source_revision_id"], descriptor, lock=lock)
    suffix = " FOR UPDATE" if lock else ""
    candidate = cur.execute("SELECT * FROM canonical_article_revisions WHERE transformation_key=%s" + suffix,
                            (prior["transformation_key"],)).fetchone()
    rounds = cur.execute("SELECT * FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s" + suffix,
                         (prior["source_fetch_job_id"],)).fetchall()
    if (not candidate or len(rounds) != 1
            or str(captured["source_observation_id"]) != marker["source_observation_id"]
            or normalize_captured_document(captured) != candidate["normalized_source_document"]):
        raise ValueError(_INVALID)
    attempt = rounds[0]
    _verify_failure(cur, prior, candidate, attempt)
    source = candidate["normalized_source_document"]
    patch = marker["patch"]
    version = auto._auto_prompt_version(
        source, context=patch, profile_version=HELD_PATCH_PROFILE, prompt_hash=attempt["prompt_hash"],
    )
    if version is None:
        raise ValueError(_INVALID)
    reply, paths = _reselect(source, attempt["response"], patch)
    options = {"prompt_version": version, "profile_version": HELD_PATCH_PROFILE}
    document = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, document, response=reply, **options)
    if not validation.passed:
        raise ValueError(_INVALID)
    auto.require_current_publication_checks(source, document, saved_prompt_version=version)
    rewritten = validation.report["changed_prose_slots"]
    auto.require_distinct_generated_introduction(source, document, rewritten_paths=rewritten)
    auto.require_preserved_display_quotations(source, document, rewritten_paths=rewritten)
    auto.require_required_procedure_actions(source, document, rewritten_paths=rewritten)
    auto.require_component_installation_modality(source, document, rewritten_paths=rewritten)
    require_authored_procedure_scope(source, document, rewritten_paths=rewritten)
    require_workshop_revision(source, document, candidate["canonical_article_revision_id"])
    evidence = {
        "prior_job_id": str(prior["source_fetch_job_id"]),
        "prior_revision_id": str(candidate["canonical_article_revision_id"]),
        "descriptor_snapshot_id": str(descriptor), "source_observation_id": str(captured["source_observation_id"]),
        "prior_document_hash": candidate["rewrite_result_hash"], "prior_validation_hash": candidate["validation_hash"],
        "prior_checkpoint_hash": digest_json(prior["checkpoint"]), "prior_error_code": _CLAUSE,
        "archived_attempt": store._correction_round_bindings(rounds)[0],
        "archived_input_hash": attempt["input_hash"], "guard_version": version,
        "repaired_document_hash": digest_json(document), "repaired_response_hash": digest_json(reply),
        "paths": paths, "new_model_dispatches": 0,
    }
    return _Plan(source, document, validation, evidence, _key(article, captured, PROFILE), attempt, reply)


def resolve_held_patch_recovery(cur, job, article, candidate, *, publishing=False):
    """Recreate the exact selection for publication and subsequent evidence reads."""
    audit = job["checkpoint"].get(CHECKPOINT)
    metadata = candidate["model_metadata"]
    if (not isinstance(audit, dict) or set(audit) != {"actor", "reason", "evidence"}
            or not _valid_audit(audit["actor"], audit["reason"]) or not isinstance(audit["evidence"], dict)
            or metadata != {"transformation_method": METHOD, "model": OPENAI_MODEL,
                            "profile_version": PROFILE, CHECKPOINT: audit}
            or job["source_version"] != METHOD or job["rewrite_profile_version"] != PROFILE
            or job["max_attempts"] != 1 or job["retry_count"] != 0
            or any(candidate[key] != job[key] for key in (
                "source_revision_id", "canonical_article_id", "normalization_version",
                "transformation_key", "rewrite_profile_version",
            ))
            or cur.execute("""SELECT 1 FROM canonical_article_rewrite_attempts
                WHERE source_fetch_job_id=%s OR canonical_article_revision_id=%s LIMIT 1""",
                (job["source_fetch_job_id"], candidate["canonical_article_revision_id"])).fetchone()):
        raise ValueError(_INVALID)
    if publishing and (not transform_owner_matches(article, job) or article["current_canonical_revision_id"] is not None):
        raise ValueError(_STALE)
    try:
        prior_id = UUID(audit["evidence"]["prior_job_id"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(_INVALID) from None
    prior = cur.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (prior_id,)).fetchone()
    plan = _rebuild(cur, article, prior, lock=publishing)
    if (plan.evidence != audit["evidence"] or job["request_generation"] != prior["request_generation"] + 1
            or job["transformation_key"] != plan.key or job["source_revision_id"] != prior["source_revision_id"]
            or job["canonical_article_id"] != prior["canonical_article_id"]
            or candidate["normalized_source_document"] != plan.source or candidate["canonical_document"] != plan.document):
        raise ValueError(_INVALID)
    return plan


def recover_held_patch(repo, canonical_article_id, *, expected_job_id, expected_source_revision_id,
                       actor, reason, expected_repaired_hash=None, apply=False, hooks=None):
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
        plan = _rebuild(cur, article, prior, lock=apply)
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
