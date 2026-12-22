"""Retained editorial corrections against a single automatic rollout delivery."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from autodata_ingestion import held_draft, held_rewrite, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion import retained_held_patch as repair, universal_validation
from autodata_ingestion.article_lifecycle import run_article_job
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_REWRITE_PROFILE, NORMALIZATION_VERSION, digest_json,
)
from autodata_ingestion.rollout_model_lane import claim_rollout_model_job
from autodata_ingestion.source_job_persistence import ensure_article_job
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from lifecycle_support import fresh_database, runtime
from test_first_draft_recovery_worker import scope_fixture_article
from test_held_rewrite import (
    Draft, _ACCEPTED, _EXTRA_SOURCE, _PUBLISHED, _REAR, _REPLACEMENT, _SOURCE, _TORQUE, _TORQUE_ACTION, _WRONG_SIDE,
)
from test_held_scope_repair import _OMITTED, _PRIOR, _REFERRAL
from test_held_wording_repair import _COVER, _check_repair_publication, _edit
from test_procedure_rewrite_full import document, response
from test_published_rewrite import _saved_publication
from test_rollout_model_lane import rollout
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import source_job
from test_source_revision_reprojection import all_rows


_REJECTIONS = [(_SOURCE[:-1], "REWRITE_UNCHANGED"), ("Take the rear pump cover off.", "REWRITE_DIRECTION_MUTATION")]


class _SpecDraft(Draft):
    def complete_json(self, prompt):
        slots = json.loads(prompt)["slots"]
        return {
            "introduction": "This procedure describes pump cover removal.",
            "replacements": [
                held_draft._row(slot, slot["text"] if slot["required_action"] == "retain" else self.texts[slot["text"]])
                for slot in slots
            ],
        }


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


@pytest.mark.parametrize("first,code", _REJECTIONS)
def test_failed_rollout_requires_the_original_verdict_and_every_rejected_passage(first, code):
    source = document(_SOURCE, _TORQUE, _EXTRA_SOURCE, *_REAR)
    result = rewrite.rewrite_ordered_document(
        source, context={}, profile_version=AUTOMATIC_REWRITE_PROFILE, client=Draft(first, rear=_WRONG_SIDE),
    )
    assert result.error_code == code
    raw = result.raw_response
    version = auto._auto_prompt_version(source, context={}, prompt_hash=result.prompt_hash)
    rejected = repair._failed_rollout_paths(source, raw, prompt_version=version, error_code=code)
    edits = {_COVER: _edit(_SOURCE, first, _REPLACEMENT)}
    edits.update({f"/blocks/{i}/text": _edit(text, _WRONG_SIDE[text], _REAR[text]) for i, text in enumerate(_REAR, 3)})
    assert rejected == edits.keys()
    saved = deepcopy(raw)
    options = {"rejected": rejected, "preserve_reasons": True, "invalid": repair._INVALID}
    reply, paths = repair._apply_wording_edits(source, raw, edits, **options)
    assert paths == list(edits) and raw == saved
    assert reply["replacements"][1:3] == raw["replacements"][1:3]
    for path in edits:
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            repair._apply_wording_edits(source, raw, {k: v for k, v in edits.items() if k != path}, **options)

    other = next(error for _, error in _REJECTIONS if error != code)
    damaged = deepcopy(raw)
    damaged["replacements"][2]["text"] = "Install the seal."
    for draft, claimed in ((raw, other), (reply, code), (damaged, code)):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            repair._failed_rollout_paths(source, draft, prompt_version=version, error_code=claimed)


def _failed_archive(monkeypatch, first, code, *, extra=None, spec=_TORQUE):
    extra = extra or {}
    client = _SpecDraft if spec == _TORQUE_ACTION else Draft
    source = document(_SOURCE, spec, _EXTRA_SOURCE, *extra)
    vehicle = {"region": "US", "make": "Fixture", "model": "Concept", "trim": "Touring", "year": 2022}
    draft = rewrite.rewrite_ordered_document(
        source, context=vehicle, profile_version=AUTOMATIC_REWRITE_PROFILE, client=client(first, rear=extra),
    )
    assert draft.error_code == code
    created = datetime.now(timezone.utc)
    job_id, revision = uuid4(), uuid4()
    identity = {"canonical_article_id": uuid4(), "provider_slug": "bankone",
                "source_vehicle_ref": "fixture", "source_article_ref": "pump"}
    article = {**identity, "vehicle_id": uuid4(), "current_source_revision_id": uuid4(),
               "target_normalization_version": NORMALIZATION_VERSION, "descriptor_source_snapshot_id": uuid4()}
    captured = {
        "source_observation_id": uuid4(), "source_fetch_job_id": job_id, "request_generation": 0,
        "source_fingerprint": "f" * 64, "projection_version": "source-projection-v1",
        "captured_at": created + timedelta(seconds=1), "captured_context": {"vehicle": vehicle},
    }
    owner = {
        "canonical_article_id": article["canonical_article_id"],
        "source_revision_id": article["current_source_revision_id"],
        "rewrite_profile_version": AUTOMATIC_REWRITE_PROFILE, "normalization_version": NORMALIZATION_VERSION,
        "transformation_key": held_rewrite._key(article, captured, AUTOMATIC_REWRITE_PROFILE),
    }
    snapshot = rollout()
    marker = {key: snapshot[key] for key in ("rollout_id", "source_sha", "cutoff")}
    prior = {
        **identity, **owner, "job_kind": "article", "source_fetch_job_id": job_id,
        "canonical_vehicle_id": article["vehicle_id"], "created_at": created, "request_generation": 0,
        "retryable": False, "retry_count": 1, "max_attempts": 1, "next_attempt_at": None,
        "lease_owner": None, "heartbeat_at": None, "lease_expires_at": None, "lease_token": 2,
        "status": "dead_letter", "phase": "validating", "error_code": code,
        "checkpoint": {"normalized_document": source, "normalized_hash": digest_json(source),
                       "new_article_rollout": {**marker, "max_model_attempts": 1},
                       "rollout_model_observation_id": str(captured["source_observation_id"]),
                       "candidate_revision_id": str(revision), "rewrite_error_code": code},
    }
    candidate = {
        **owner, "canonical_article_revision_id": revision, "model_metadata": draft.model_metadata,
        "normalized_source_document": source, "normalized_source_hash": draft.input_hash,
        "canonical_document": draft.document, "rewrite_result_hash": draft.output_hash,
        "validation_report": {}, "validation_hash": digest_json({}), "review_status": "UNREVIEWED",
        "status": "building", "published_at": None,
        **{f"canonical_{key}": value for key, value in repair.project_ordered_document(source).items()},
    }
    attempt = {
        **draft.model_metadata, "rewrite_attempt_id": uuid4(), "source_fetch_job_id": job_id,
        "canonical_article_revision_id": revision, "status": "failed", "error_code": code,
        "dispatched_at": created + timedelta(seconds=2), "completed_at": created + timedelta(seconds=3),
        "attempt_number": 1, "lease_token": 2, "input_hash": draft.input_hash,
        "response": draft.raw_response, "response_hash": digest_json(draft.raw_response),
    }
    rounds = [attempt]

    def read(sql, params):
        assert sql.lstrip().startswith("SELECT")
        records = Mock()
        if "canonical_article_source_revisions" in sql:
            records.fetchone.return_value = captured
        elif "canonical_article_rewrite_attempts" in sql:
            records.fetchall.return_value = rounds
        elif "canonical_article_revisions" in sql:
            records.fetchone.return_value = candidate
        else:
            assert "canonical_article_reviews" in sql
            records.fetchone.return_value = None
        return records

    cur = Mock(execute=read)
    rights = Mock()
    monkeypatch.setattr(held_rewrite, "source_bound_rewrite_source_allowed", lambda *args, **kwargs: True)
    monkeypatch.setattr(repair.store, "_require_source_bound_rewrite_rights", rights)
    monkeypatch.setattr(repair, "_source_evidence", lambda *args, **kwargs: captured)
    monkeypatch.setattr(repair, "normalize_captured_document", lambda row: source)
    return SimpleNamespace(cur=cur, article=article, prior=prior, rights=rights, captured=captured,
                           rounds=rounds, candidate=candidate)


def test_retained_editor_only_reopens_the_failing_field_when_the_whole_draft_passes():
    source = document(_SOURCE, *([_EXTRA_SOURCE] * 12))
    draft = response(_PUBLISHED, *([_ACCEPTED] * 12), introduction="This procedure describes pump cover removal.")
    observation = SimpleNamespace(
        context=SimpleNamespace(descriptor={"title": "Pump replacement"}), source_document=source, vehicle={},
    )
    extraction = universal_validation.prepare_extraction(observation, source)
    assert not repair.wording_correction_paths(source, draft["replacements"])
    options = {"invalid": repair._INVALID, "universal_extraction": extraction}
    reply, paths = repair._apply_wording_edits(source, draft, _edits(), **options)
    assert paths == [_COVER] and reply["replacements"][0]["text"] == _REPLACEMENT
    extra = _edit(_EXTRA_SOURCE, _ACCEPTED, "Look for seal damage.")
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair._apply_wording_edits(source, draft, {**_edits(), "/blocks/1/text": extra}, **options)


@pytest.mark.parametrize("spec", [_TORQUE, _TORQUE_ACTION])
def test_structured_repair_binds_the_same_observation_and_checks_each_field(monkeypatch, spec):
    first, code = _REJECTIONS[0]
    archive = _failed_archive(monkeypatch, first, code, spec=spec)
    checkpoint = archive.prior["checkpoint"]
    source = checkpoint["normalized_document"]
    context = archive.captured["captured_context"]
    context["descriptor"] = {"title": "Pump replacement"}
    archive.captured["source_document"] = source
    observation = SimpleNamespace(
        context=SimpleNamespace(**context), source_document=source, vehicle=context["vehicle"],
    )
    extraction = universal_validation.prepare_extraction(observation, source)
    edits = {_COVER: _edit(_SOURCE, first, _REPLACEMENT)}

    def rebuild(*, lock=False):
        return repair._rebuild(archive.cur, archive.article, archive.prior, lock=lock, wording_edits=edits)

    # The same archived evidence without an extraction uses the historical pooled score.
    assert rebuild().universal_extraction is None
    checkpoint["universal_extraction"] = extraction
    if spec == _TORQUE_ACTION:
        # An immutable instruction still fails as prose even after the cover step is repaired.
        for lock in (False, True):
            with pytest.raises(QualityHold, match=WORDING_LOW) as error:
                rebuild(lock=lock)
            assert error.value.report["fields_below_minimum"] == ["service_procedures/0/steps/1/action"]
        return

    plan = rebuild()
    assert plan.universal_extraction == extraction == rebuild(lock=True).universal_extraction
    monkeypatch.setattr(repair, "_archived_held_parent", lambda *args, **kwargs: (archive.prior, plan.evidence))
    job = {"request_generation": 1, "transformation_key": plan.key, "checkpoint": {"universal_extraction": extraction},
           "source_revision_id": archive.prior["source_revision_id"],
           "canonical_article_id": archive.prior["canonical_article_id"]}
    candidate = {"normalized_source_document": source, "canonical_document": plan.document}
    args = archive.cur, job, archive.article, candidate
    assert repair.resolve_held_patch_recovery(*args).reply == plan.reply
    del job["checkpoint"]["universal_extraction"]
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair.resolve_held_patch_recovery(*args)

    other_vehicle = SimpleNamespace(context=observation.context, source_document=source, vehicle={"make": "Other"})
    checkpoint["universal_extraction"] = universal_validation.prepare_extraction(other_vehicle, source)
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_BINDING_MISMATCH$"):
        rebuild()


@pytest.mark.parametrize("first,code", _REJECTIONS)
def test_rebuild_binds_failed_rollout_without_opening_ordinary_held_scheduling(monkeypatch, first, code):
    archive = _failed_archive(monkeypatch, first, code)
    cur, article, prior = archive.cur, archive.article, archive.prior
    rights, captured, candidate = archive.rights, archive.captured, archive.candidate
    rounds = archive.rounds
    [attempt] = rounds

    def rebuild(edit):
        return repair._rebuild(cur, article, prior, lock=True, wording_edits={_COVER: edit})

    edit = _edit(_SOURCE, first, _REPLACEMENT)
    plan = rebuild(edit)
    rights.assert_called_once_with(cur, prior, article)
    assert plan.validation.passed and plan.reply["replacements"][0]["text"] == _REPLACEMENT
    assert plan.evidence["rejected_paths"] == [_COVER] and plan.evidence["new_model_dispatches"] == 0
    assert "scope_rejected_paths" not in plan.evidence
    assert plan.evidence["rollout"]["vehicle_hash"] == digest_json(captured["captured_context"]["vehicle"])
    assert plan.evidence["prior_draft_hash"] == attempt["response_hash"]
    assert rebuild(edit).evidence == plan.evidence
    with pytest.raises(ValueError, match="^HELD_REWRITE_EVIDENCE_INVALID$"):
        held_rewrite._binding(cur, article, prior, HELD_REWRITE_PROFILE)
    with pytest.raises(QualityHold, match=WORDING_LOW):
        rebuild(_edit(_SOURCE, first, _PUBLISHED))
    for field in ("source_sha256", "prior_sha256"):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            rebuild({**edit, field: "0" * 64})
    for record, field, value in (
        (attempt, "status", "ambiguous"), (attempt, "response_hash", "0" * 64), (attempt, "attempt_number", 2),
        (attempt, "provider", "other"), (candidate, "status", "validated"),
        (captured, "captured_context", {"vehicle": {}}), (prior["checkpoint"], "rewrite_failure", {}),
    ):
        with monkeypatch.context() as changed:
            changed.setitem(record, field, value)
            with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
                rebuild(edit)
    rights.side_effect = ValueError("SOURCE_BOUND_REWRITE_SOURCE_UNAVAILABLE")
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        rebuild(edit)
    rights.side_effect = None
    rounds.append(deepcopy(attempt))
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        rebuild(edit)


@pytest.mark.parametrize("first,code", _REJECTIONS)
def test_repair_requires_hashed_current_scope_edits_separate_from_archived_rejections(monkeypatch, first, code):
    archive = _failed_archive(monkeypatch, first, code, extra={_REFERRAL: _OMITTED})
    [attempt] = archive.rounds
    saved = deepcopy(attempt)
    path = "/blocks/3/text"
    cover = _edit(_SOURCE, first, _REPLACEMENT)
    referral = _edit(_REFERRAL, _OMITTED, _PRIOR)
    edits = {_COVER: cover, path: referral}

    def rebuild(changes):
        return repair._rebuild(archive.cur, archive.article, archive.prior, lock=True, wording_edits=changes)

    plan = rebuild(edits)
    assert plan.validation.passed and plan.evidence["new_model_dispatches"] == 0
    assert plan.evidence["rejected_paths"] == [_COVER]
    assert plan.evidence["scope_rejected_paths"] == [path]
    assert plan.evidence["prior_draft_hash"] == saved["response_hash"]
    assert plan.evidence["wording_edits"] == edits
    assert plan.reply["replacements"][3] == {**saved["response"]["replacements"][3], "text": _PRIOR}
    assert rebuild(edits).evidence == plan.evidence and attempt == saved
    assert not repair._rollout_scope_paths(plan.source, plan.reply, {_COVER})

    for changes in (
        {_COVER: cover}, {path: referral},
        {**edits, path: {**referral, "source_sha256": "0" * 64}},
        {**edits, path: {**referral, "prior_sha256": "0" * 64}},
        {**edits, "/blocks/2/text": _edit(_EXTRA_SOURCE, _ACCEPTED, "Check the seal for cracking.")},
    ):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            rebuild(changes)
    with pytest.raises(ValueError, match="^REWRITE_CLAUSE_MUTATION$"):
        rebuild({**edits, path: {**referral, "text": "Take the pump housing's relief valve off."}})


def test_rollout_replay_rederives_the_current_scope_receipt(monkeypatch):
    first, code = _REJECTIONS[1]
    archive = _failed_archive(monkeypatch, first, code, extra={_REFERRAL: _OMITTED})
    edits = {_COVER: _edit(_SOURCE, first, _REPLACEMENT), "/blocks/3/text": _edit(_REFERRAL, _OMITTED, _PRIOR)}
    plan = repair._rebuild(archive.cur, archive.article, archive.prior, lock=False, wording_edits=edits)
    evidence = deepcopy(plan.evidence)
    monkeypatch.setattr(repair, "_archived_held_parent", lambda *args, **kwargs: (archive.prior, evidence))
    job = {"request_generation": 1, "transformation_key": plan.key,
           "source_revision_id": archive.prior["source_revision_id"],
           "canonical_article_id": archive.prior["canonical_article_id"]}
    candidate = {"normalized_source_document": plan.source, "canonical_document": plan.document}
    args = archive.cur, job, archive.article, candidate
    assert repair.resolve_held_patch_recovery(*args).reply == plan.reply
    del evidence["scope_rejected_paths"]
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair.resolve_held_patch_recovery(*args)


def test_rollout_binding_requires_a_single_original_admission(monkeypatch):
    snapshot = rollout()
    rollout_marker = {key: snapshot[key] for key in ("rollout_id", "source_sha", "cutoff")}
    rollout_marker["max_model_attempts"] = 1
    observation = str(uuid4())
    checkpoint = {"new_article_rollout": rollout_marker, "rollout_model_observation_id": observation}
    prior = {
        "request_generation": 0, "max_attempts": 1, "lease_token": 2, "lease_expires_at": None,
        "heartbeat_at": None, "created_at": datetime.now(timezone.utc), "checkpoint": checkpoint,
        "rewrite_profile_version": AUTOMATIC_REWRITE_PROFILE, "source_fetch_job_id": uuid4(),
        "source_revision_id": uuid4(), "error_code": WORDING_LOW,
    }
    checkpoint["normalized_hash"] = "a" * 64
    observed = {"source_observation_id": observation}
    candidate = {"rewrite_result_hash": "b" * 64}
    attempt = {"rewrite_attempt_id": uuid4(), "prompt_hash": "c" * 64, "response_hash": "d" * 64}
    binding = Mock(return_value=observed)
    monkeypatch.setattr(repair, "_binding_source", binding)
    monkeypatch.setattr(repair, "_verified_candidate", Mock(return_value=(candidate, attempt)))
    marker, _, _ = repair._rollout_binding(None, {}, prior, lock=False)
    assert marker["source_observation_id"] == observation
    binding.assert_called_once_with(None, {}, prior, HELD_REWRITE_PROFILE)
    for changed in (
        {"request_generation": 1}, {"max_attempts": 2}, {"lease_token": 1}, {"checkpoint": {}},
        {"checkpoint": {**checkpoint, "source_bound_rewrite": {}}},
        {"checkpoint": {**checkpoint, "rollout_model_observation_id": str(uuid4())}},
        {"checkpoint": {**checkpoint, "new_article_rollout": {**rollout_marker, "max_model_attempts": True}}},
        {"checkpoint": {**checkpoint, "new_article_rollout": {**rollout_marker, "source_sha": "unknown"}}},
    ):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            repair._rollout_binding(None, {}, {**prior, **changed}, lock=False)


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
def rollout_hold(runtime, request):
    text, code = getattr(request, "param", (_PUBLISHED, WORDING_LOW))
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
    run_article_job(runtime.repo, lease, registry={}, object_store=runtime.objects, model_client=_SpecDraft(text))
    prior = source_job(runtime, job)
    assert prior["error_code"] == code and prior["request_generation"] == 0
    return {
        "expected_job_id": job, "expected_source_revision_id": prior["source_revision_id"],
        "wording_edits": {_COVER: _edit(_SOURCE, text, _REPLACEMENT)},
        "actor": "fixture", "reason": "Repair the retained first draft.",
    }


@pytest.mark.parametrize("rollout_hold", [(_PUBLISHED, WORDING_LOW), *_REJECTIONS], indirect=True)
def test_rollout_wording_preview_publish_and_receipt_replay(runtime, rollout_hold):
    _check_repair_publication(runtime, rollout_hold, [_REPLACEMENT, _TORQUE, _ACCEPTED])
    revision, attempt, reply = _saved_publication(runtime, rollout_hold["expected_source_revision_id"])
    expected = deepcopy(attempt["response"])
    expected["replacements"][0]["text"] = _REPLACEMENT
    assert reply == expected
    job = source_job(runtime, runtime.read_current()["job_id"])
    checkpoint = job["checkpoint"]
    prior = source_job(runtime, rollout_hold["expected_job_id"])
    assert checkpoint["universal_extraction"] == prior["checkpoint"]["universal_extraction"]
    assert checkpoint["workshop_quality"]["fields_below_minimum"] == []
    assert checkpoint["universal_article"]["revision_id"] == str(revision["canonical_article_revision_id"])
    assert checkpoint["universal_article"]["article"]["specifications"]["torque"][0]["value"] == "18 N·m."
    audit = checkpoint[repair.CHECKPOINT]
    assert audit["evidence"]["rollout"]["lease_token"] == 2
    if attempt["status"] == "failed":
        assert audit["evidence"]["rejected_paths"] == [_COVER]
        assert audit["evidence"]["prior_draft_hash"] == attempt["response_hash"]
    else:
        assert "rejected_paths" not in audit["evidence"]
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
