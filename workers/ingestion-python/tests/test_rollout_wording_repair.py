"""Retained editorial corrections against a single automatic rollout delivery."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from autodata_ingestion import held_draft, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion import retained_held_patch as repair
from autodata_ingestion.article_lifecycle import run_article_job
from autodata_ingestion.article_lifecycle_types import AUTOMATIC_REWRITE_PROFILE, HELD_REWRITE_PROFILE, NORMALIZATION_VERSION
from autodata_ingestion.rollout_model_lane import claim_rollout_model_job
from autodata_ingestion.source_job_persistence import ensure_article_job
from autodata_ingestion.workshop_quality import WORDING_LOW
from lifecycle_support import fresh_database, runtime
from test_first_draft_recovery_worker import scope_fixture_article
from test_held_rewrite import Draft, _ACCEPTED, _EXTRA_SOURCE, _PUBLISHED, _REPLACEMENT, _SOURCE, _TORQUE
from test_held_wording_repair import _COVER, _check_repair_publication, _edit
from test_procedure_rewrite_full import document
from test_published_rewrite import _saved_publication
from test_rollout_model_lane import rollout
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import source_job
from test_source_revision_reprojection import all_rows


def _edits():
    return {_COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)}


def test_rollout_wording_preserves_every_reason_and_checks_unedited_rows(monkeypatch):
    source = document(_SOURCE, _TORQUE, _EXTRA_SOURCE)
    context = {"region": "US", "trim": "Touring"}
    result = rewrite.rewrite_ordered_document(
        source, context=context, profile_version=AUTOMATIC_REWRITE_PROFILE, client=Draft(_PUBLISHED),
    )
    assert result.error_code is None
    raw = result.raw_response
    raw["replacements"][0]["reason"] = "Rephrase the removal step."
    saved = deepcopy(raw)
    options = {"invalid": "HELD_PATCH_RECOVERY_INVALID", "preserve_reasons": True}
    reply, paths = repair._apply_wording_edits(source, raw, _edits(), **options)
    assert paths == [_COVER] and raw == saved
    saved["replacements"][0]["text"] = _REPLACEMENT
    assert reply == saved
    version = auto._auto_prompt_version(
        source, context=context, profile_version=AUTOMATIC_REWRITE_PROFILE, prompt_hash=result.prompt_hash,
    )
    candidate = auto.render_auto(source, reply, prompt_version=version)
    checked = auto.validate_auto(source, candidate, response=reply, prompt_version=version)
    assert checked.passed
    repair._check_recovered_document(source, candidate, checked, version, uuid4())

    select = held_draft._select

    def changed_retention(*args, **kwargs):
        selected, rejected = select(*args, **kwargs)
        selected["replacements"][1]["text"] = "Tighten the bolts to 28 N·m."
        return selected, rejected

    monkeypatch.setattr(held_draft, "_select", changed_retention)
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair._apply_wording_edits(source, raw, _edits(), **options)


def test_rollout_binding_requires_a_single_original_admission(monkeypatch):
    snapshot = rollout()
    rollout_marker = {key: snapshot[key] for key in ("rollout_id", "source_sha", "cutoff")}
    rollout_marker["max_model_attempts"] = 1
    observation = str(uuid4())
    checkpoint = {"new_article_rollout": rollout_marker, "rollout_model_observation_id": observation}
    prior = {
        "request_generation": 0, "max_attempts": 1, "lease_token": 2, "lease_expires_at": None,
        "heartbeat_at": None, "created_at": datetime.now(timezone.utc), "checkpoint": checkpoint,
    }
    observed = {"source_observation_id": observation}
    binding = Mock(return_value=(observed, "unused"))
    monkeypatch.setattr(repair, "_binding", binding)
    assert repair._rollout_binding(None, {}, prior) == observed
    binding.assert_called_once_with(None, {}, prior, HELD_REWRITE_PROFILE)
    for changed in (
        {"request_generation": 1}, {"max_attempts": 2}, {"lease_token": 1}, {"checkpoint": {}},
        {"checkpoint": {**checkpoint, "source_bound_rewrite": {}}},
        {"checkpoint": {**checkpoint, "rollout_model_observation_id": str(uuid4())}},
        {"checkpoint": {**checkpoint, "new_article_rollout": {**rollout_marker, "max_model_attempts": True}}},
        {"checkpoint": {**checkpoint, "new_article_rollout": {**rollout_marker, "source_sha": "unknown"}}},
    ):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            repair._rollout_binding(None, {}, {**prior, **changed})


@pytest.mark.parametrize("change", ["job", "generation", "lease", "metadata", "before_capture", "late_admission"])
def test_rollout_receipt_requires_the_original_claim_and_dispatch(change):
    created = datetime.now(timezone.utc)
    prior = {"source_fetch_job_id": uuid4(), "request_generation": 0, "lease_token": 2, "created_at": created}
    captured = {**prior, "captured_at": created + timedelta(seconds=1), "captured_context": {"vehicle": {"trim": "LX"}}}
    metadata = {"provider": "openai", "model": repair.OPENAI_MODEL, "profile_version": AUTOMATIC_REWRITE_PROFILE,
                "prompt_hash": "a" * 64}
    candidate = {"model_metadata": dict(metadata)}
    attempt = {**metadata, "lease_token": 2, "dispatched_at": created + timedelta(seconds=2),
               "completed_at": created + timedelta(seconds=3)}
    args = prior, {"source_observation_id": str(uuid4())}, captured, candidate, attempt, "full-prose-auto-prompt-v55"
    receipt = repair._rollout_evidence(*args)
    assert receipt["request_generation"] == 0 and receipt["lease_token"] == 2
    if change == "job":
        captured["source_fetch_job_id"] = uuid4()
    elif change == "generation":
        captured["request_generation"] = 1
    elif change == "lease":
        attempt["lease_token"] = 1
    elif change == "metadata":
        candidate["model_metadata"]["prompt_version"] = "full-prose-auto-prompt-v55"
    elif change == "before_capture":
        attempt["dispatched_at"] = created
    else:
        prior["created_at"] = created + timedelta(seconds=2)
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair._rollout_evidence(*args)


@pytest.fixture
def rollout_hold(runtime):
    scope_fixture_article(runtime)
    runtime.servers["bankone"].body(f"<p>{_SOURCE}</p><p>{_TORQUE}</p><p>{_EXTRA_SOURCE}</p>".encode())
    job = ensure_article_job(runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
                             rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE).job_id
    snapshot = rollout()
    snapshot["reservations"].append({"job_id": str(job)})
    marker = {key: snapshot[key] for key in ("rollout_id", "source_sha", "cutoff")}
    marker["max_model_attempts"] = 1
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE source_fetch_jobs SET max_attempts=1, checkpoint=%s WHERE source_fetch_job_id=%s",
                     (Jsonb({"new_article_rollout": marker}), job))
    assert run_job(runtime, job, None, registry=runtime.registry)
    lease = claim_rollout_model_job(runtime.repo, snapshot, worker_id=uuid4())
    assert lease.job_id == job and lease.token == 2
    run_article_job(runtime.repo, lease, registry={}, object_store=runtime.objects, model_client=Draft(_PUBLISHED))
    prior = source_job(runtime, job)
    assert prior["error_code"] == WORDING_LOW and prior["request_generation"] == 0
    return {
        "expected_job_id": job, "expected_source_revision_id": prior["source_revision_id"],
        "wording_edits": _edits(), "actor": "fixture", "reason": "Repair the retained first draft.",
    }


def test_rollout_wording_preview_publish_and_receipt_replay(runtime, rollout_hold):
    _check_repair_publication(runtime, rollout_hold, [_REPLACEMENT, _TORQUE, _ACCEPTED])
    revision, attempt, reply = _saved_publication(runtime, rollout_hold["expected_source_revision_id"])
    expected = deepcopy(attempt["response"])
    expected["replacements"][0]["text"] = _REPLACEMENT
    assert reply == expected
    job = source_job(runtime, runtime.read_current()["job_id"])
    audit = job["checkpoint"][repair.CHECKPOINT]
    assert audit["evidence"]["rollout"]["lease_token"] == 2
    # Matching audit copies cannot replace the receipt derived from the original admission.
    del audit["evidence"]["rollout"]
    revision["model_metadata"][repair.CHECKPOINT] = audit
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                              (runtime.article_id,)).fetchone()
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            repair.resolve_held_patch_recovery(cur, job, article, revision)


def test_rollout_wording_rechecks_the_observation_before_apply(runtime, rollout_hold):
    preview = repair.recover_held_patch(runtime.repo, runtime.article_id, **rollout_hold)
    with runtime.repo.connect() as conn:
        conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
                        '{rollout_model_observation_id}', to_jsonb(gen_random_uuid()::text))
                        WHERE source_fetch_job_id=%s""", (rollout_hold["expected_job_id"],))
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair.recover_held_patch(runtime.repo, runtime.article_id, **rollout_hold, apply=True,
                                  expected_repaired_hash=preview["repaired_document_hash"])
    assert all_rows(runtime.repo) == before
