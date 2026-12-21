"""A failed source-bound response is editable only with its original no-reply admission."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

import test_rollout_wording_repair as rollout
from autodata_ingestion import held_rewrite, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion import retained_held_patch as repair
from autodata_ingestion.article_lifecycle_types import SOURCE_BOUND_REWRITE_PROFILE, digest_json
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from test_assembly_label_retention import _reply, _shaft_document
from test_held_rewrite import Draft, _PUBLISHED, _REAR, _REPLACEMENT, _SOURCE, _WRONG_SIDE
from test_held_scope_repair import _OMITTED, _PRIOR, _REFERRAL
from test_held_wording_repair import _COVER, _edit, _FIT, _INSTALL


_SIMILAR = "Remove the cover from the pump carefully."
_PROSE = "REWRITE_PROSE_TOO_SIMILAR"
_UNCHANGED = "REWRITE_UNCHANGED"
_INVALID = "^HELD_PATCH_RECOVERY_INVALID$"


def _archive(monkeypatch, first=_SIMILAR, code=_PROSE, extra=None):
    extra = extra or {}
    archive = rollout._failed_archive(monkeypatch, first, code, extra=extra)
    prior, candidate = archive.prior, archive.candidate
    original = archive.original = deepcopy(prior)
    original.update(phase="rewriting", error_code="MODEL_TRANSPORT_FAILED")
    del original["checkpoint"]["rewrite_error_code"], original["checkpoint"]["candidate_revision_id"]
    [attempt] = archive.rounds
    lost = {
        **attempt, "created_at": archive.captured["captured_at"], "provider": "inception", "model": "mercury-3",
        "status": "ambiguous", "error_code": "MODEL_DELIVERY_AMBIGUOUS",
        "canonical_article_revision_id": None, "response": None, "response_hash": None,
    }
    archive.lost_rounds = [lost]
    archive.original_candidate = None
    source = candidate["normalized_source_document"]
    draft = rewrite.rewrite_ordered_document(
        source, context={}, profile_version=SOURCE_BOUND_REWRITE_PROFILE, client=Draft(first, rear=extra),
    )
    assert draft.error_code == code
    marker = {
        "version": 1, "actor": "fixture", "reason": "Use the original observation.",
        "prior_job_id": str(original["source_fetch_job_id"]), "prior_generation": 0,
        "source_revision_id": str(original["source_revision_id"]),
    }
    checkpoint = prior["checkpoint"]
    del checkpoint["new_article_rollout"], checkpoint["rollout_model_observation_id"]
    checkpoint["source_bound_rewrite"] = marker
    key = held_rewrite._key(archive.article, archive.captured, SOURCE_BOUND_REWRITE_PROFILE)
    created = lost["completed_at"] + timedelta(seconds=1)
    prior.update(rewrite_profile_version=SOURCE_BOUND_REWRITE_PROFILE, transformation_key=key, lease_token=1,
                 request_generation=1, created_at=created, source_fetch_job_id=uuid4())
    candidate.update(rewrite_profile_version=SOURCE_BOUND_REWRITE_PROFILE, transformation_key=key,
                     model_metadata=draft.model_metadata)
    attempt.update(source_fetch_job_id=prior["source_fetch_job_id"], rewrite_attempt_id=uuid4(), lease_token=1,
                   created_at=created, dispatched_at=created + timedelta(seconds=1),
                   completed_at=created + timedelta(seconds=2), profile_version=SOURCE_BOUND_REWRITE_PROFILE,
                   prompt_hash=draft.prompt_hash, response=draft.raw_response,
                   response_hash=digest_json(draft.raw_response))
    archive.edits = {_COVER: _edit(_SOURCE, first, _REPLACEMENT)}
    read_rollout = archive.cur.execute

    def read(sql, params):
        assert sql.lstrip().startswith("SELECT")
        result = Mock()
        if "FROM source_fetch_jobs" in sql:
            result.fetchone.return_value = {
                original["source_fetch_job_id"]: original, prior["source_fetch_job_id"]: prior,
            }.get(params[0])
        elif "canonical_article_rewrite_attempts" in sql:
            result.fetchall.return_value = {
                original["source_fetch_job_id"]: archive.lost_rounds, prior["source_fetch_job_id"]: archive.rounds,
            }.get(params[0], [])
            result.fetchone.return_value = None
        elif "canonical_article_revisions" in sql and params[0] == original["transformation_key"]:
            result.fetchone.return_value = archive.original_candidate
        else:
            return read_rollout(sql, params)
        return result

    archive.cur.execute = read
    return archive


def _rebuild(archive, *, lock=False):
    return repair._rebuild(archive.cur, archive.article, archive.prior, lock=lock, wording_edits=archive.edits)


@pytest.mark.parametrize("first,code", [(_SIMILAR, _PROSE), (_SOURCE, _UNCHANGED)])
def test_bound_editor_requires_every_failed_passage_and_preserves_the_rest(monkeypatch, first, code):
    extra = {_INSTALL: "Take the filter out of the pump."}
    if code == _UNCHANGED:
        extra["Remove the seal."] = "Take off the seal (2)."
    archive = _archive(monkeypatch, first, code, extra)
    archive.edits["/blocks/3/text"] = _edit(_INSTALL, extra[_INSTALL], _FIT)
    if code == _UNCHANGED:
        archive.edits["/blocks/4/text"] = _edit("Remove the seal.", extra["Remove the seal."], "Take the seal off.")
    [attempt] = archive.rounds
    saved = deepcopy(attempt)
    plan = _rebuild(archive, lock=True)
    assert archive.rights.call_args_list == [
        call(archive.cur, archive.original, archive.article), call(archive.cur, archive.prior, archive.article),
    ]
    assert plan.validation.passed and attempt == saved and plan.attempt == attempt
    assert plan.evidence["new_model_dispatches"] == 0 and plan.evidence["prior_draft_hash"] == attempt["response_hash"]
    assert plan.evidence["rejected_paths"] == list(archive.edits)
    assert plan.evidence["source_bound_rewrite"]["original"]["attempt"]["response_hash"] is None
    for row in saved["response"]["replacements"]:
        if row["path"] in archive.edits:
            row["text"] = archive.edits[row["path"]]["text"]
    assert plan.reply == saved["response"]
    assert _rebuild(archive).evidence == plan.evidence
    errors = archive.candidate["model_metadata"]["passage_errors"]
    for incomplete in (errors[1:], list(reversed(errors))):
        with monkeypatch.context() as patch:
            patch.setitem(archive.candidate["model_metadata"], "passage_errors", incomplete)
            with pytest.raises(ValueError, match=_INVALID):
                _rebuild(archive)
    for path in list(archive.edits):
        edit = archive.edits.pop(path)
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(archive)
        archive.edits[path] = edit


def test_binding_requires_both_grants_and_the_original_transport_record(monkeypatch):
    archive = _archive(monkeypatch)
    original, captured, prior = archive.original, archive.captured, archive.prior
    marker = prior["checkpoint"]["source_bound_rewrite"]
    [lost] = archive.lost_rounds
    [attempt] = archive.rounds
    for row, field, changed in (
        (original, "error_code", "MODEL_DELIVERY_AMBIGUOUS"), (original, "lease_token", 1),
        (original, "request_generation", 1), (original, "source_revision_id", uuid4()),
        (original, "transformation_key", prior["transformation_key"]), (original, "retry_count", 2),
        (original["checkpoint"], "rollout_model_observation_id", str(uuid4())),
        (original["checkpoint"], "normalized_hash", "0" * 64), (captured, "source_fetch_job_id", uuid4()),
        (captured, "captured_at", lost["completed_at"]), (captured["captured_context"], "vehicle", {"year": 2025}),
        (lost, "status", "failed"), (lost, "model", repair.OPENAI_MODEL), (lost, "lease_token", 1),
        (lost, "response", {}), (lost, "response_hash", "a" * 64), (lost, "canonical_article_revision_id", uuid4()),
        (lost, "input_hash", "0" * 64), (lost, "prompt_hash", attempt["prompt_hash"]),
        (lost, "completed_at", None), (lost, "dispatched_at", prior["created_at"]),
        (marker, "version", True), (marker, "prior_generation", False), (marker, "actor", ""),
        (marker, "prior_job_id", str(uuid4())), (marker, "source_revision_id", str(uuid4())),
        (prior, "request_generation", 2), (prior, "created_at", lost["dispatched_at"]),
        (attempt, "created_at", lost["dispatched_at"]), (attempt, "response_hash", "a" * 64),
        (attempt, "provider", "inception"), (attempt, "status", "succeeded"),
        (archive.candidate["model_metadata"], "passage_errors", []),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(row, field, changed)
            with pytest.raises(ValueError, match=_INVALID):
                _rebuild(archive)
    for rounds in (archive.lost_rounds, archive.rounds):
        rounds.append(deepcopy(rounds[0]))
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(archive)
        rounds.pop()
    archive.original_candidate = {"canonical_article_revision_id": uuid4()}
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(archive)
    archive.original_candidate = None
    with monkeypatch.context() as patch:
        patch.setattr(repair, "normalize_captured_document", lambda row: {})
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(archive)
    archive.rights.side_effect = [None, ValueError("SOURCE_BOUND_REWRITE_SOURCE_UNAVAILABLE")]
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(archive)


def test_bound_editor_rejects_other_passage_failures_even_with_hashed_corrections(monkeypatch):
    archive = _archive(monkeypatch, extra=_WRONG_SIDE)
    errors = archive.candidate["model_metadata"]["passage_errors"]
    assert {row["code"] for row in errors} == {_PROSE, "REWRITE_DIRECTION_MUTATION"}
    for index, source in enumerate(_REAR, 3):
        archive.edits[f"/blocks/{index}/text"] = _edit(source, _WRONG_SIDE[source], _REAR[source])
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(archive)


def test_repair_replays_the_error_and_validates_hashes_and_final_quality(monkeypatch):
    archive = _archive(monkeypatch)
    for field in ("source_sha256", "prior_sha256"):
        with monkeypatch.context() as patch:
            patch.setitem(archive.edits[_COVER], field, "0" * 64)
            with pytest.raises(ValueError, match=_INVALID):
                _rebuild(archive)
    archive.edits[_COVER] = _edit(_SOURCE, _SIMILAR, _PUBLISHED)
    with pytest.raises(QualityHold, match=WORDING_LOW):
        _rebuild(archive)
    [attempt] = archive.rounds
    attempt["response"]["replacements"][0]["text"] = _SOURCE
    attempt["response_hash"] = digest_json(attempt["response"])
    archive.edits[_COVER] = _edit(_SOURCE, _SOURCE, _REPLACEMENT)
    archive.candidate["model_metadata"]["passage_errors"] = [{"path": _COVER, "code": _UNCHANGED}]
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(archive)


def _publication(archive, plan):
    audit = {"actor": "editor", "reason": "Resolve each rejected passage.", "evidence": deepcopy(plan.evidence)}
    job = {
        **archive.prior, "source_fetch_job_id": uuid4(), "request_generation": 2, "retry_count": 0,
        "source_version": repair.METHOD, "rewrite_profile_version": repair.PROFILE, "transformation_key": plan.key,
        "checkpoint": {repair.CHECKPOINT: audit},
    }
    article = {
        **archive.article, "current_job_id": job["source_fetch_job_id"], "request_generation": 2,
        "target_rewrite_profile_version": repair.PROFILE, "current_canonical_revision_id": None,
    }
    candidate = {
        **archive.candidate, "canonical_article_revision_id": uuid4(), "rewrite_profile_version": repair.PROFILE,
        "transformation_key": plan.key, "canonical_document": plan.document,
        "model_metadata": {
            "transformation_method": repair.METHOD, "model": repair.OPENAI_MODEL,
            "profile_version": repair.PROFILE, repair.CHECKPOINT: audit,
        },
    }
    return archive.cur, job, article, candidate


def test_bound_replay_rechecks_scope_and_both_delivery_records(monkeypatch):
    archive = _archive(monkeypatch, extra={_REFERRAL: _OMITTED})
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(archive)
    archive.edits["/blocks/3/text"] = _edit(_REFERRAL, _OMITTED, _PRIOR)
    plan = _rebuild(archive)
    assert plan.evidence["scope_rejected_paths"] == ["/blocks/3/text"]
    args = _publication(archive, plan)
    audit = args[1]["checkpoint"][repair.CHECKPOINT]
    assert repair.resolve_held_patch_recovery(*args, publishing=True).evidence == plan.evidence
    assert repair.resolve_held_patch_recovery(*args).reply == plan.reply
    for attempt in (archive.lost_rounds[0], archive.rounds[0]):
        with monkeypatch.context() as patch:
            patch.setitem(attempt, "dispatched_at", attempt["dispatched_at"] + timedelta(microseconds=1))
            with pytest.raises(ValueError, match=_INVALID):
                repair.resolve_held_patch_recovery(*args)
    audit["evidence"]["source_bound_rewrite"]["original"]["attempt"]["attempt_id"] = str(uuid4())
    with pytest.raises(ValueError, match=_INVALID):
        repair.resolve_held_patch_recovery(*args)


def _assembly_archive(monkeypatch, *, label_error=_PROSE, incomplete=False):
    source, labels, prose = _shaft_document()
    if incomplete:
        source["blocks"][0]["text"] = "Other assembly"
    raw = _reply(source, labels, prose)
    rows = {row["path"]: row for row in raw["replacements"]}
    # Most rewritten labels passed v55. Restoration must cover those rows too.
    for path in labels:
        row = rows[path]
        words = row["text"].split()
        row.update(action="rewrite", text=" ".join([*words[:-1], "Hardware"]), reason="")
    if label_error == _PROSE:
        rows[labels[2]]["text"] = "Tool: " + repair._get(source, labels[2])
    elif label_error == _UNCHANGED:
        rows[labels[0]]["text"] = repair._get(source, labels[0])
    rejected = {
        "/blocks/13/text": "4.7. Inspect the seal for cracks now.",
        "/blocks/26/text": "9.5. Install the pump cover.",
    }
    for path, text in rejected.items():
        rows[path]["text"] = text
    # Exercise both real prompt builders and the original failed-draft validation.
    with monkeypatch.context() as patch:
        patch.setattr(rollout, "document", lambda *args: source)
        patch.setattr(Draft, "complete_json", lambda self, prompt: deepcopy(raw))
        archive = _archive(monkeypatch, code=label_error or _PROSE)
    archive.edits = {path: _edit(repair._get(source, path), text, prose[path]) for path, text in rejected.items()}
    return archive, labels, prose


@pytest.mark.parametrize("label_error", [_PROSE, _UNCHANGED])
def test_bound_assembly_replay_restores_every_label_after_v55_failure(monkeypatch, label_error):
    archive, labels, prose = _assembly_archive(monkeypatch, label_error=label_error)
    [attempt] = archive.rounds
    saved = deepcopy(attempt)
    failures = archive.candidate["model_metadata"]["passage_errors"]
    assert [row["code"] for row in failures if row["path"] in labels] == [label_error]
    plan = _rebuild(archive)
    assert _rebuild(archive, lock=True).evidence == plan.evidence
    evidence = plan.evidence
    assert evidence["guard_version"] == auto.ASSEMBLY_LABEL_GUARD
    assert evidence["prior_guard_version"] == auto._PROSE_PROMPT_VERSION
    assert evidence["retained_assembly_paths"] == labels and len(labels) == 31
    assert evidence["prior_draft_hash"] == saved["response_hash"] and attempt == saved
    assert evidence["rejected_paths"] == sorted(row["path"] for row in failures)
    assert evidence["wording_edits"] == archive.edits and evidence["new_model_dispatches"] == 0
    assert evidence["paths"] == [
        row["path"] for row in saved["response"]["replacements"]
        if row["path"] in labels or row["path"] in archive.edits
    ]
    assert plan.validation.passed and plan.validation.report["retained_paths"] == labels
    assert plan.validation.report["changed_prose_slots"] == list(prose)
    assert repair.reviewed_labels(plan.source, evidence) == {path: [repair._get(plan.source, path)] for path in labels}
    for row in plan.reply["replacements"]:
        path = row["path"]
        if path in labels:
            assert row["action"] == "retain" and row["text"] == repair._get(plan.source, path)
        else:
            assert row["action"] == "rewrite" and row["text"] == prose[path]
    args = _publication(archive, plan)
    assert repair.resolve_held_patch_recovery(*args, publishing=True).evidence == evidence
    assert repair.resolve_held_patch_recovery(*args).reply == plan.reply

    # Both copies agree on the tampered audit. Reconstruct the paths from source.
    audit = args[1]["checkpoint"][repair.CHECKPOINT]["evidence"]
    for altered in (labels[:-1], list(reversed(labels))):
        with monkeypatch.context() as patch:
            patch.setitem(audit, "retained_assembly_paths", altered)
            with pytest.raises(ValueError, match=_INVALID):
                repair.reviewed_labels(plan.source, audit)
            with pytest.raises(ValueError, match=_INVALID):
                repair.resolve_held_patch_recovery(*args)

    # Changing a label in the archived reply leaves the restored document identical.
    row = next(row for row in attempt["response"]["replacements"] if row["path"] == labels[-1])
    row["text"] = row["text"].replace("Hardware", "Tooling")
    attempt["response_hash"] = digest_json(attempt["response"])
    assert _rebuild(archive).document == plan.document
    with pytest.raises(ValueError, match=_INVALID):
        repair.resolve_held_patch_recovery(*args)


def test_bound_assembly_rejects_unproved_retention_and_incomplete_edits(monkeypatch):
    archive, labels, _ = _assembly_archive(monkeypatch, label_error=_UNCHANGED)
    [attempt] = archive.rounds
    source = archive.candidate["normalized_source_document"]
    for path in list(archive.edits):
        with monkeypatch.context() as patch:
            patch.delitem(archive.edits, path)
            with pytest.raises(ValueError, match=_INVALID):
                _rebuild(archive)
    row = next(row for row in attempt["response"]["replacements"] if row["path"] == labels[3])
    with monkeypatch.context() as patch:
        patch.setitem(archive.edits, labels[3], _edit(repair._get(source, labels[3]), row["text"], "Other tool"))
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(archive)
    for action, text, code in (
        ("retain", repair._get(source, labels[3]), _UNCHANGED),
        ("rewrite", "J 123 Insert", "REWRITE_TECHNICAL_MUTATION"),
    ):
        row.update(action=action, text=text, reason="Changed label.")
        attempt["response_hash"] = digest_json(attempt["response"])
        failures = auto.failed_rewrite_passages(source, attempt["response"], prompt_version=auto._PROSE_PROMPT_VERSION)
        assert {"path": labels[3], "code": code} in failures
        archive.candidate["model_metadata"]["passage_errors"] = failures
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(archive)


def test_bound_assembly_requires_the_complete_source_and_a_rejected_label(monkeypatch):
    archive, _, _ = _assembly_archive(monkeypatch, incomplete=True)
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(archive)

    # With only prose failures the ordinary v55 scoring still counts every label.
    archive, labels, _ = _assembly_archive(monkeypatch, label_error=None)
    assert not any(row["path"] in labels for row in archive.candidate["model_metadata"]["passage_errors"])
    with pytest.raises(QualityHold, match=WORDING_LOW):
        _rebuild(archive)
