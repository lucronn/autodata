"""A no-reply v11 delivery can only lead back to its bound v9 wording hold."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from autodata_ingestion import held_rewrite, procedure_normalize, procedure_rewrite as rewrite
from autodata_ingestion import procedure_rewrite_auto as auto, retained_held_patch as repair
from autodata_ingestion.article_lifecycle_types import (
    HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE, NORMALIZATION_VERSION, digest_json,
)
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from test_held_rewrite import _ACCEPTED, _PUBLISHED, _REPLACEMENT, _SOURCE, _proposals, failed_mixed_edit
from test_held_wording_repair import _COVER, _FIT, _SELECTED, _edit
from test_retained_bound_rewrite import _publication


_INVALID = "^HELD_PATCH_RECOVERY_INVALID$"


def _prompt_hash(job):
    profile, checkpoint = job["rewrite_profile_version"], job["checkpoint"]
    context = rewrite.rewrite_prompt_context(profile, checkpoint, None)
    prompt = rewrite.build_rewrite_prompt(checkpoint["normalized_document"], context=context, profile_version=profile)
    return sha256(prompt.encode()).hexdigest()


@pytest.fixture
def archive(monkeypatch, failed_mixed_edit):
    _, prior, _, _ = failed_mixed_edit
    source = prior["checkpoint"]["normalized_document"]
    marker = prior["checkpoint"]["source_bound_rewrite"]
    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    identity = {"canonical_article_id": uuid4(), "source_vehicle_ref": "fixture",
                "source_article_ref": "pump", "provider_slug": "bankone"}
    article = {**identity, "vehicle_id": uuid4(), "current_source_revision_id": uuid4(),
               "target_normalization_version": NORMALIZATION_VERSION, "descriptor_source_snapshot_id": uuid4(),
               "current_canonical_revision_id": None, "target_rewrite_profile_version": HELD_FEEDBACK_PROFILE,
               "request_generation": 11, "current_job_id": uuid4()}
    captured = {
        "source_observation_id": uuid4(), "source_fetch_job_id": uuid4(), "request_generation": 0,
        "source_fingerprint": "f" * 64, "projection_version": "source-projection-v1",
        "captured_context": {"vehicle": {}},
    }
    common = {
        **identity, "job_kind": "article", "source_version": "lifecycle-v1",
        "normalization_version": NORMALIZATION_VERSION,
        "source_revision_id": article["current_source_revision_id"], "canonical_vehicle_id": article["vehicle_id"],
        "retryable": False, "retry_count": 1, "max_attempts": 1, "next_attempt_at": None, "lease_owner": None,
        "heartbeat_at": None, "lease_expires_at": None, "lease_token": 1,
    }
    checkpoint = {
        "refresh_actor": "editor", "refresh_reason": "Resolve overlap.", "normalized_document": source,
        "normalized_hash": digest_json(source),
    }
    marker.update(version=1, prior_generation=9, prior_job_id=str(uuid4()),
                  source_observation_id=str(captured["source_observation_id"]), source_hash=digest_json(source))
    edit = {
        **common, "source_fetch_job_id": uuid4(), "request_generation": 10, "created_at": created,
        "rewrite_profile_version": HELD_EDIT_PROFILE, "status": "needs_review", "phase": "publishing",
        "error_code": WORDING_LOW, "transformation_key": held_rewrite._key(article, captured, HELD_EDIT_PROFILE),
        "checkpoint": {**checkpoint, "source_bound_rewrite": marker, "rewrite_error_code": None},
    }
    raw = _proposals(_SELECTED, _ACCEPTED, "Take the cap off.", _FIT)
    context = rewrite.rewrite_prompt_context(HELD_EDIT_PROFILE, edit["checkpoint"], None)
    draft = rewrite.resolve_rewrite_response(source, raw, HELD_EDIT_PROFILE, context)
    options = {"prompt_version": auto._PROSE_PROMPT_VERSION, "profile_version": HELD_EDIT_PROFILE}
    document = auto.render_auto(source, draft, **options)
    validation = auto.validate_auto(source, document, response=draft, **options)
    revision = uuid4()
    metadata = {"provider": "openai", "model": repair.OPENAI_MODEL, "profile_version": HELD_EDIT_PROFILE,
                "prompt_hash": _prompt_hash(edit)}
    candidate = {
        **{key: edit[key] for key in ("canonical_article_id", "source_revision_id", "transformation_key",
                                     "normalization_version", "rewrite_profile_version")},
        "canonical_article_revision_id": revision, "model_metadata": metadata,
        "normalized_source_document": source, "normalized_source_hash": digest_json(source),
        "canonical_document": document, "rewrite_result_hash": digest_json(document),
        "validation_report": validation.report, "validation_hash": digest_json(validation.report),
        "review_status": "UNREVIEWED", "status": "validated", "published_at": None,
        **{f"canonical_{key}": value for key, value in repair.project_ordered_document(document).items()},
    }
    edit["checkpoint"].update(candidate_revision_id=str(revision), validation_hash=candidate["validation_hash"],
                              workshop_quality=held_rewrite.assess_workshop_revision(source, document, revision))
    attempt = {
        **metadata, "rewrite_attempt_id": uuid4(), "source_fetch_job_id": edit["source_fetch_job_id"],
        "canonical_article_revision_id": revision, "status": "succeeded", "error_code": None,
        "created_at": created, "dispatched_at": created + timedelta(seconds=1),
        "completed_at": created + timedelta(seconds=2), "attempt_number": 1, "lease_token": 1,
        "input_hash": digest_json(source), "response": raw, "response_hash": digest_json(raw),
    }
    # The v6 history is fixed. Rebuild the v9 hold and v11 feedback through the real binding and prompt code.
    bind = held_rewrite._binding
    earlier = deepcopy(marker), edit["transformation_key"]

    def bind_prior(cur, article, job, profile):
        if profile == HELD_EDIT_PROFILE:
            return earlier
        return bind(cur, article, job, profile)

    monkeypatch.setattr(held_rewrite, "_binding", bind_prior)
    monkeypatch.setattr(procedure_normalize, "normalize_captured_document", lambda row: source)
    monkeypatch.setattr(repair, "normalize_captured_document", lambda row: source)
    monkeypatch.setattr(repair, "_source_evidence", lambda *args, **kwargs: captured)
    rights = Mock(return_value=True)
    monkeypatch.setattr(held_rewrite, "source_bound_rewrite_source_allowed", rights)
    cur = MagicMock()
    archive = SimpleNamespace(cur=cur, article=article, edit=edit, rounds=[attempt], candidate=candidate,
                              lost_rounds=[], feedback_candidate=None, rights=rights, review=None,
                              edits={_COVER: _edit(_SOURCE, _SELECTED, _REPLACEMENT)})

    def read(sql, params=()):
        result = Mock()
        result.fetchone.return_value = None
        if sql == "SET TRANSACTION READ ONLY":
            return result
        assert sql.lstrip().startswith("SELECT")
        if "FROM canonical_article_source_revisions" in sql:
            result.fetchone.return_value = captured
        elif "FROM canonical_articles" in sql:
            result.fetchone.return_value = article
        elif "FROM source_fetch_jobs WHERE source_fetch_job_id" in sql:
            if params[0] == edit["source_fetch_job_id"]:
                result.fetchone.return_value = edit
            elif params[0] == article["current_job_id"]:
                result.fetchone.return_value = archive.prior
        elif "FROM canonical_article_rewrite_attempts" in sql:
            if "status='succeeded'" in sql:
                result.fetchone.return_value = attempt
            elif "OR canonical_article_revision_id" not in sql:
                archived = params[0] == edit["source_fetch_job_id"]
                result.fetchall.return_value = archive.rounds if archived else archive.lost_rounds
        elif "FROM canonical_article_revisions WHERE transformation_key" in sql:
            archived = params[0] == edit["transformation_key"]
            result.fetchone.return_value = candidate if archived else archive.feedback_candidate
        elif "FROM canonical_article_reviews" in sql:
            result.fetchone.return_value = archive.review
        else:
            assert "FROM source_fetch_jobs" in sql or "status='published'" in sql
        return result

    cur.execute.side_effect = read
    feedback, key = bind(cur, article, edit, HELD_FEEDBACK_PROFILE)
    feedback["patch"].pop("selection", None)  # Historical pooled selector, before joint selection.
    prior = archive.prior = {
        **common, "source_fetch_job_id": article["current_job_id"], "request_generation": 11,
        "created_at": created + timedelta(seconds=3), "rewrite_profile_version": HELD_FEEDBACK_PROFILE,
        "status": "dead_letter", "phase": "rewriting", "error_code": "LEASE_ATTEMPTS_EXHAUSTED",
        "transformation_key": key, "checkpoint": {**deepcopy(checkpoint), "source_bound_rewrite": feedback},
    }
    archive.lost_rounds.append({
        **attempt, "source_fetch_job_id": prior["source_fetch_job_id"], "rewrite_attempt_id": uuid4(),
        "profile_version": HELD_FEEDBACK_PROFILE, "prompt_hash": _prompt_hash(prior), "status": "ambiguous",
        "error_code": "MODEL_DELIVERY_AMBIGUOUS", "canonical_article_revision_id": None,
        "response": None, "response_hash": None, "created_at": prior["created_at"],
        "dispatched_at": created + timedelta(seconds=4), "completed_at": created + timedelta(seconds=5),
    })
    return archive


def _rebuild(a, *, lock=False):
    return repair._rebuild(a.cur, a.article, a.prior, lock=lock, wording_edits=a.edits)


def test_feedback_receipt_replays_only_the_bound_edit(archive):
    a = archive
    saved = deepcopy((a.edit, a.rounds, a.candidate, a.prior, a.lost_rounds))
    plan = _rebuild(a)
    assert plan.validation.passed and plan.attempt == a.rounds[0]
    assert plan.reply["replacements"][0]["text"] == _REPLACEMENT
    evidence = plan.evidence
    assert evidence["prior_job_id"] == str(a.prior["source_fetch_job_id"])
    assert evidence["archived_edit"]["job_id"] == str(a.edit["source_fetch_job_id"])
    assert evidence["archived_attempt"]["response_hash"] == a.rounds[0]["response_hash"]
    assert evidence["ambiguous_feedback"]["attempt"]["response_hash"] is None
    assert evidence["new_model_dispatches"] == 0 and evidence["paths"] == [_COVER]
    assert _rebuild(a, lock=True).evidence == evidence
    assert saved == (a.edit, a.rounds, a.candidate, a.prior, a.lost_rounds)


def test_feedback_rejects_a_reply_or_an_unbound_delivery(monkeypatch, archive):
    a = archive
    job, lost = a.prior, a.lost_rounds[0]
    checkpoint = job["checkpoint"]
    marker = checkpoint["source_bound_rewrite"]
    for row, field, changed in (
        (job, "status", "failed"), (job, "phase", "validating"), (job, "error_code", "MODEL_TRANSPORT_FAILED"),
        (job, "retryable", True), (job, "retry_count", 2), (job, "max_attempts", 2), (job, "lease_token", 2),
        (job, "heartbeat_at", job["created_at"]), (job, "source_revision_id", uuid4()),
        (job, "transformation_key", "0" * 64), (job, "request_generation", 12),
        (checkpoint, "candidate_revision_id", None), (checkpoint, "normalized_document", {}),
        (checkpoint, "refresh_actor", ""), (marker, "version", True), (marker, "prior_generation", 10.0),
        (marker, "prior_job_id", str(uuid4())), (marker, "prior_response_hash", "0" * 64),
        (marker, "source_observation_id", str(uuid4())), (marker, "prior_attempt_id", str(uuid4())),
        (marker, "prior_evidence_hash", "0" * 64), (marker["patch"], "draft", {}),
        (marker["patch"], "feedback", {}), (lost, "status", "failed"), (lost, "error_code", None),
        (lost, "provider", "inception"), (lost, "model", "other"), (lost, "attempt_number", 2),
        (lost, "lease_token", 2), (lost, "source_fetch_job_id", uuid4()), (lost, "profile_version", HELD_EDIT_PROFILE),
        (lost, "response", {}), (lost, "response_hash", "0" * 64), (lost, "canonical_article_revision_id", uuid4()),
        (lost, "dispatched_at", None), (lost, "completed_at", None), (lost, "completed_at", job["created_at"]),
        (lost, "created_at", a.edit["created_at"]), (lost, "input_hash", "0" * 64),
        (lost, "prompt_hash", a.rounds[0]["prompt_hash"]),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(row, field, changed)
            with pytest.raises(ValueError, match=_INVALID):
                _rebuild(a)
    a.feedback_candidate = {"canonical_article_revision_id": uuid4()}
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(a)


def test_feedback_rechecks_the_v9_hold_and_current_rights(monkeypatch, archive):
    a = archive
    attempt, candidate = a.rounds[0], a.candidate
    for row, field, changed in (
        (a.edit, "source_revision_id", uuid4()), (a.edit, "request_generation", 9),
        (a.edit, "status", "dead_letter"), (a.edit, "error_code", "REWRITE_UNCHANGED"),
        (a.edit, "lease_token", 2), (a.edit, "lease_expires_at", a.edit["created_at"]),
        (a.edit["checkpoint"], "workshop_quality", {}), (a.edit["checkpoint"], "refresh_reason", "Other"),
        (candidate, "status", "published"), (candidate, "review_status", "APPROVED"),
        (candidate["model_metadata"], "extra", True), (candidate, "validation_hash", "0" * 64),
        (attempt, "prompt_hash", a.lost_rounds[0]["prompt_hash"]), (attempt, "response_hash", "0" * 64),
        (attempt, "completed_at", a.lost_rounds[0]["completed_at"]), (attempt, "status", "ambiguous"),
        (attempt, "response", {}), (attempt, "canonical_article_revision_id", uuid4()),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(row, field, changed)
            with pytest.raises(ValueError, match=_INVALID):
                _rebuild(a)
    for rounds in (a.lost_rounds, a.rounds):
        rounds.append(deepcopy(rounds[0]))
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(a)
        rounds.pop()
    a.review = {"decision": "approved"}
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(a)
    a.review = None
    a.rights.return_value = False
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(a)


def test_feedback_requires_selected_text_hashes_and_final_quality(archive):
    a = archive
    for edits in (None, {}, {_COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)},
                  {_COVER: _edit(_PUBLISHED, _SELECTED, _REPLACEMENT)}):
        a.edits = edits
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(a)
    a.edits = {_COVER: _edit(_SOURCE, _SELECTED, _PUBLISHED)}
    with pytest.raises(QualityHold, match=WORDING_LOW):
        _rebuild(a)


def test_feedback_replay_requires_successor_of_v11_and_both_receipts(monkeypatch, archive):
    a = archive
    plan = _rebuild(a)
    cur, job, article, candidate = _publication(a, plan)
    article["request_generation"] = job["request_generation"] = a.prior["request_generation"] + 1
    args = cur, job, article, candidate
    assert repair.resolve_held_patch_recovery(*args, publishing=True).evidence == plan.evidence
    assert repair.resolve_held_patch_recovery(*args).reply == plan.reply
    evidence = job["checkpoint"][repair.CHECKPOINT]["evidence"]
    for row, field, changed in (
        (job, "request_generation", a.edit["request_generation"] + 1),
        (evidence, "prior_job_id", str(a.edit["source_fetch_job_id"])),
        (evidence["archived_edit"], "checkpoint_hash", "0" * 64),
        (evidence["ambiguous_feedback"]["attempt"], "attempt_id", str(uuid4())),
        (a.rounds[0], "dispatched_at", a.rounds[0]["dispatched_at"] + timedelta(microseconds=1)),
        (a.lost_rounds[0], "completed_at", a.lost_rounds[0]["completed_at"] + timedelta(seconds=1)),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(row, field, changed)
            with pytest.raises(ValueError, match=_INVALID):
                repair.resolve_held_patch_recovery(*args)
    article["current_job_id"] = a.prior["source_fetch_job_id"]
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_STALE$"):
        repair.resolve_held_patch_recovery(*args, publishing=True)


def test_feedback_preview_and_locked_apply_require_the_current_owner(monkeypatch, archive):
    a = archive
    repo = MagicMock()
    repo.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = a.cur
    publish = Mock(return_value=uuid4())
    monkeypatch.setattr(repair, "_publish_archived_reply_repair", publish)
    args = repo, a.article["canonical_article_id"]
    options = {
        "expected_job_id": a.prior["source_fetch_job_id"], "expected_source_revision_id": a.prior["source_revision_id"],
        "actor": "editor", "reason": "Clarify pump cover removal.", "wording_edits": a.edits,
    }
    preview = repair.recover_held_patch(*args, **options)
    assert preview["revision_id"] is None and preview["new_model_dispatches"] == 0
    options.update(apply=True, expected_repaired_hash="0" * 64)
    with pytest.raises(ValueError, match=_INVALID):
        repair.recover_held_patch(*args, **options)
    options.update(expected_repaired_hash=preview["repaired_document_hash"])
    with monkeypatch.context() as patch:
        patch.setitem(a.article, "request_generation", 10)
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_STALE$"):
            repair.recover_held_patch(*args, **options)
    publish.assert_not_called()
    a.cur.execute.reset_mock()
    result = repair.recover_held_patch(*args, **options)
    assert result["revision_id"] == str(publish.return_value)
    publish.assert_called_once()
    reads = [call.args for call in a.cur.execute.call_args_list]
    assert all(sql.endswith(" FOR UPDATE") for sql, _ in reads[:2])
    assert any(sql.endswith(" FOR SHARE NOWAIT") and params == (a.edit["source_fetch_job_id"],)
               for sql, params in reads)
    for job in (a.prior, a.edit):
        assert any("canonical_article_rewrite_attempts" in sql and sql.endswith(" FOR UPDATE")
                   and params == (job["source_fetch_job_id"],) for sql, params in reads)
