"""One explicit Terra rewrite from a held article, through the actual publication worker."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import json
from unittest.mock import Mock
from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from autodata_ingestion import held_rewrite, procedure_rewrite_sentence_correction as sentence_correction
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE, HELD_PASSAGE_FORMAT, HELD_PATCH_PROFILE,
    HELD_REWRITE_PROFILE, NORMALIZATION_VERSION, digest_json,
)
from autodata_ingestion.held_rewrite import schedule_held_rewrite
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.source_job_persistence import (
    ProfileRefreshRequired, claim_source_job, ensure_article_job, refresh_article_job, schedule_source_bound_rewrite,
)
from autodata_ingestion.workshop_quality import WORDING_LOW
from lifecycle_support import fresh_database, runtime, seed_snapshot
from test_first_draft_recovery_worker import scope_fixture_article
from test_published_rewrite import (
    _PUBLISHED, _REPLACEMENT, _SOURCE, _TORQUE, _assert_passage_prompt, _reply, _set_queued_format,
)
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import WorkerStopped, schedule, source_job, stop_after_candidate
from test_source_revision_reprojection import all_rows


# Historic prompt hashes include this instruction, which is distinct from
# the standalone torque label used by newly prepared articles.
_TORQUE_ACTION = "Tighten the bolts to 18 N·m."
_EXTRA_SOURCE = "Inspect the seal for cracks."
_ACCEPTED = "Check for cracks in the seal."
_REAR = {
    "Inspect the rear seal of the pump for damage.": "Check for damage to the pump's rear seal.",
    "Remove the rear cover from the housing.": "Take off the housing's rear cover.",
}
_WRONG_SIDE = {source: text.replace("rear", "rear left") for source, text in _REAR.items()}


class Draft:
    _model = OPENAI_MODEL

    def __init__(self, text, *, rear=_REAR):
        self.text = text
        self.texts = {_SOURCE: text, _EXTRA_SOURCE: _ACCEPTED, **rear}
        self.prompts = []

    def complete_json(self, prompt):
        payload = json.loads(prompt)
        self.prompts.append(payload)
        if "slots" in payload:
            slots = payload["slots"]
            reply = _reply({"slots": slots[:2]}, self.text)
            for slot in slots[2:]:
                reply["replacements"].append({
                    "block_id": slot["block_id"], "path": slot["path"], "action": "rewrite",
                    "text": self.texts[slot["text"]], "reason": "",
                })
            return reply
        proposals = [
            {"slot": item["slot"], "candidates": [self.texts[item.get("source", item.get("statement"))]] * 3}
            for item in payload.get("passages") or payload["statements"]
        ]
        reply = {"rewrites": proposals}
        if payload.get("profile_version") == HELD_REWRITE_PROFILE:
            reply["introduction"] = "This procedure describes pump cover removal."
        return reply


def _first_draft(runtime, draft, extra_passages):
    scope_fixture_article(runtime)
    extra = "".join(f"<p>{text}</p>" for text in extra_passages)
    runtime.servers["bankone"].body(f"<p>{_SOURCE}</p><p>{_TORQUE}</p>{extra}".encode())
    job_id = ensure_article_job(
        runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    ).job_id
    assert run_job(runtime, job_id, draft, registry=runtime.registry)
    return job_id, runtime.read_current()["source_revision_id"]


def _held(runtime, kind="first", *, extra_passages=()):
    draft = Draft(_PUBLISHED if kind == "first" else "Install the cover on the pump.")
    job_id, source_id = _first_draft(runtime, draft, extra_passages)
    if kind == "second":
        job_id = schedule_source_bound_rewrite(
            runtime.repo, runtime.article_id, expected_job_id=job_id, expected_source_revision_id=source_id,
            actor="fixture", reason="Use retained source.",
        ).job_id
        assert run_job(runtime, job_id, Draft(_PUBLISHED))
    if kind in ("wording", "technical"):
        job_id = schedule(runtime, job_id, source_id, first_draft=True).job_id
        assert run_job(runtime, job_id, Draft(_PUBLISHED if kind == "wording" else _SOURCE))
        assert len(attempt_rows(runtime, job_id)) == 2
    prior = source_job(runtime, job_id)
    if kind == "technical":
        assert (prior["status"], prior["phase"]) == ("dead_letter", "rewriting")
        assert prior["error_code"] == "REWRITE_ACTION_MUTATION"
    else:
        assert (prior["status"], prior["phase"], prior["error_code"]) == ("needs_review", "publishing", WORDING_LOW)
    runtime.reset_counters()
    return {
        "expected_job_id": job_id, "expected_source_revision_id": source_id,
        "actor": "fixture", "reason": "Rewrite the exact retained article.",
    }


@pytest.mark.parametrize("kind", ["wording", "technical", "second"])
def test_held_rewrite_is_exact_and_resumes_without_repeating_delivery(runtime, kind):
    arguments = _held(runtime, kind)
    prior_id = arguments["expected_job_id"]
    before = all_rows(runtime.repo)
    assert schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before

    def apply(_):
        return schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(apply, range(2))
    assert first.job_id == second.job_id and first.created != second.created
    job_id = first.job_id
    model = Draft(_REPLACEMENT)
    assert not run_job(runtime, None, model)
    with pytest.raises(WorkerStopped):
        run_job(runtime, job_id, model, hooks=stop_after_candidate)
    assert runtime.read_current()["content_origin"] == "source"
    runtime.expire_lease(job_id)
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job_id, None)
    current = runtime.read_current()
    assert current["content_origin"] == "canonical", runtime.diagnostics()
    assert current["source_revision_id"] == arguments["expected_source_revision_id"]
    assert _REPLACEMENT in current["body"] and _TORQUE in current["body"]
    assert not source_job(runtime, job_id)["checkpoint"]["workshop_quality"]["below_minimum"]
    [attempt] = attempt_rows(runtime, job_id)
    assert (attempt["provider"], attempt["model"], attempt["profile_version"]) == (
        "openai", OPENAI_MODEL, HELD_REWRITE_PROFILE,
    )
    assert len(model.prompts) == 1 and runtime.counters()["source"] == 0
    joined = apply(None)
    assert not joined.created and joined.job_id == job_id
    after = all_rows(runtime.repo)
    assert source_job(runtime, prior_id) in before["source_fetch_jobs"]
    for table in ("canonical_article_source_revisions", "canonical_article_source_observations"):
        assert before[table] == after[table]
    for table in ("canonical_article_revisions", "canonical_article_rewrite_attempts", "publication_events"):
        assert len(after[table]) == len(before[table]) + 1
        assert all(row in after[table] for row in before[table])


@pytest.fixture
def overflowed_correction(runtime, monkeypatch):
    draft = Draft("Install the cover on the pump.")
    draft.texts[_EXTRA_SOURCE] = _EXTRA_SOURCE
    first, source_id = _first_draft(runtime, draft, (_EXTRA_SOURCE,))
    job_id = schedule(runtime, first, source_id, first_draft=True).job_id

    # Both passages still fail after the first reply. Keep the same limit for replay.
    monkeypatch.setattr(sentence_correction, "_MAX_STATEMENTS", 1)
    model = Draft(_SOURCE)
    model.texts[_EXTRA_SOURCE] = _EXTRA_SOURCE
    assert run_job(runtime, job_id, model)
    [prompt] = model.prompts
    assert [item["source"] for item in prompt["passages"]] == [_SOURCE, _EXTRA_SOURCE]
    failed = source_job(runtime, job_id)
    assert (failed["status"], failed["phase"], failed["error_code"]) == (
        "dead_letter", "rewriting", "REWRITE_CORRECTION_INPUT_LIMIT",
    )
    [attempt] = attempt_rows(runtime, job_id)
    assert attempt["status"] == "succeeded" and attempt["canonical_article_revision_id"] is None
    runtime.reset_counters()
    return {
        "expected_job_id": job_id, "expected_source_revision_id": source_id,
        "actor": "fixture", "reason": "Rewrite a draft that exceeded the statement limit.",
    }


def test_held_rewrite_verifies_the_saved_reply_before_statement_overflow(runtime, overflowed_correction):
    arguments = overflowed_correction
    prior_id = arguments["expected_job_id"]
    prior = source_job(runtime, prior_id)
    saved = attempt_rows(runtime, prior_id)
    assert schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    model = Draft(_REPLACEMENT)
    assert run_job(runtime, job.job_id, model)
    [prompt] = model.prompts
    assert prompt["profile_version"] == HELD_REWRITE_PROFILE
    current = runtime.read_current()
    assert current["content_origin"] == "canonical", runtime.diagnostics()
    assert current["source_revision_id"] == arguments["expected_source_revision_id"]
    assert _REPLACEMENT in current["body"] and _ACCEPTED in current["body"] and _TORQUE in current["body"]
    assert source_job(runtime, prior_id) == prior and attempt_rows(runtime, prior_id) == saved
    assert runtime.counters()["source"] == 0


@pytest.mark.parametrize("change,error", [
    ("limit", "HELD_REWRITE_CORRECTION_INVALID"),
    ("prompt_hash", "REWRITE_CORRECTION_EVIDENCE_INVALID"),
])
def test_held_rewrite_rejects_unverified_statement_overflow(
    runtime, overflowed_correction, monkeypatch, change, error,
):
    arguments = overflowed_correction
    if change == "limit":
        # Two statements now fit, so replay would require a missing second response.
        monkeypatch.setattr(sentence_correction, "_MAX_STATEMENTS", 2)
    else:
        with runtime.repo.connect() as conn:
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET prompt_hash=repeat('0', 64)
                WHERE source_fetch_job_id=%s""", (arguments["expected_job_id"],))
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match=f"^{error}$"):
        schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert all_rows(runtime.repo) == before
    assert runtime.read_current()["content_origin"] == "source"


def test_held_rewrite_first_draft_preview_cli(runtime, tmp_path, capsys):
    from automatic_article_refresh import main

    arguments = _held(runtime)
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps([{
        "canonical_article_id": str(runtime.article_id),
        "expected_source_revision_id": str(arguments["expected_source_revision_id"]),
    }]))
    args = [
        "--selection", str(selection), "--actor", arguments["actor"], "--reason", arguments["reason"],
        "--rewrite-held-from", str(arguments["expected_job_id"]),
    ]
    before = all_rows(runtime.repo)
    assert main(args, repo=runtime.repo) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["action"] == "would_rewrite"
    assert all_rows(runtime.repo) == before
    assert main([*args, "--apply"], repo=runtime.repo) == 0
    [scheduled] = json.loads(capsys.readouterr().out)["items"]
    assert scheduled["action"] == "scheduled"
    assert main([*args, "--apply"], repo=runtime.repo) == 0
    [joined] = json.loads(capsys.readouterr().out)["items"]
    assert joined["action"] == "joined_existing" and joined["job_id"] == scheduled["job_id"]


@pytest.mark.parametrize("point", ["before_dispatch", "before_publication", "wrong_model"])
def test_held_rewrite_fences_source_and_model(runtime, point):
    arguments = _held(runtime)
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True).job_id
    model = Draft(_REPLACEMENT)
    changed = seed_snapshot(runtime.repo, b"changed descriptor")

    def refresh(stage):
        if stage == point:
            with runtime.repo.connect() as conn:
                conn.execute("UPDATE canonical_articles SET descriptor_source_snapshot_id=%s "
                             "WHERE canonical_article_id=%s", (changed, runtime.article_id))

    if point == "wrong_model":
        model._model = "wrong-model"
    refresh("before_dispatch")
    assert run_job(runtime, job_id, model, hooks=refresh)
    assert runtime.read_current()["content_origin"] == "source"
    assert len(model.prompts) == int(point == "before_publication")
    expected = "HELD_REWRITE_MODEL_INVALID" if point == "wrong_model" else "HELD_REWRITE_SOURCE_UNAVAILABLE"
    assert source_job(runtime, job_id)["error_code"] == expected


def test_held_rewrite_expired_lease_and_configuration_wait_require_exact_claim(runtime):
    arguments = _held(runtime)
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True).job_id
    assert claim_source_job(runtime.repo, worker_id=uuid4(), job_id=job_id).job_id == job_id
    runtime.expire_lease(job_id)
    model = Draft(_REPLACEMENT)
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job_id, None)
    assert source_job(runtime, job_id)["error_code"] == "MODEL_NOT_CONFIGURED"
    with pytest.raises(ValueError, match="HELD_REWRITE_BUSY"):
        refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="Conflicting refresh.")
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job_id, model)
    assert runtime.read_current()["content_origin"] == "canonical"
    assert len(model.prompts) == 1


def test_held_rewrite_does_not_redeliver_an_ambiguous_attempt(runtime):
    arguments = _held(runtime)
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True).job_id
    model = Draft(_REPLACEMENT)

    def stop_after_dispatch(point):
        if point == "after_model_dispatch":
            raise WorkerStopped

    with pytest.raises(WorkerStopped):
        run_job(runtime, job_id, model, hooks=stop_after_dispatch)
    runtime.expire_lease(job_id)
    assert not run_job(runtime, None, model)
    assert source_job(runtime, job_id)["status"] == "processing"
    assert not run_job(runtime, job_id, model)
    assert source_job(runtime, job_id)["status"] == "dead_letter"
    [attempt] = attempt_rows(runtime, job_id)
    assert attempt["status"] == "ambiguous" and not model.prompts
    assert runtime.read_current()["content_origin"] == "source"


def test_held_rewrite_rejects_mismatched_selection_and_quality(runtime):
    arguments = _held(runtime)
    with pytest.raises(ProfileRefreshRequired):
        refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="Wrong lane.",
                            rewrite_profile_version=HELD_REWRITE_PROFILE)
    for key in ("expected_job_id", "expected_source_revision_id"):
        with pytest.raises(ValueError, match="HELD_REWRITE_STALE"):
            schedule_held_rewrite(runtime.repo, runtime.article_id, **{**arguments, key: uuid4()}, apply=True)
    with runtime.repo.connect() as conn:
        conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint-'workshop_quality'
                        WHERE source_fetch_job_id=%s""", (arguments["expected_job_id"],))
    with pytest.raises(ValueError, match="HELD_REWRITE_CANDIDATE_INVALID"):
        schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)


def _held_v5(runtime, *, kind="first", text=_PUBLISHED):
    arguments = _held(runtime, kind, extra_passages=(_EXTRA_SOURCE,))
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert run_job(runtime, job.job_id, Draft(text))
    prior = source_job(runtime, job.job_id)
    assert prior["rewrite_profile_version"] == HELD_REWRITE_PROFILE
    assert prior["error_code"] == (WORDING_LOW if text == _PUBLISHED else "REWRITE_UNCHANGED")
    return {**arguments, "expected_job_id": job.job_id}


@pytest.mark.parametrize("kind,text,draft_format", [
    ("wording", _PUBLISHED, "held-passages-v2"),
    ("wording", _PUBLISHED, "held-passages-v3"),
    ("technical", _SOURCE, "held-passages-v3"),
])
def test_held_patch_reuses_proven_rows_and_resumes_only_by_exact_id(runtime, kind, text, draft_format):
    arguments = _held_v5(runtime, kind=kind, text=text)
    prior_id = arguments["expected_job_id"]
    [attempt] = attempt_rows(runtime, prior_id)
    before = all_rows(runtime.repo)
    assert schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before

    def apply(_):
        return schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(apply, range(2))
    assert first.created != second.created and first.job_id == second.job_id
    job_id = first.job_id
    job = source_job(runtime, job_id)
    assert job["rewrite_profile_version"] == HELD_PATCH_PROFILE and job["max_attempts"] == 1
    marker = job["checkpoint"]["source_bound_rewrite"]
    assert marker["draft_format"] == "held-passages-v3"
    if draft_format == "held-passages-v2":
        _set_queued_format(runtime, job_id, draft_format)
        assert apply(None).job_id == job_id
    assert marker["prior_attempt_id"] == str(attempt["rewrite_attempt_id"])
    assert marker["prior_response_hash"] == attempt["response_hash"]
    assert marker["prior_candidate_revision_id"] == str(attempt["canonical_article_revision_id"])
    assert marker["patch"]["targets"] == ["/blocks/0/text"]
    draft = marker["patch"]["draft"]
    assert draft["introduction"] == attempt["response"]["introduction"]
    assert [row["text"] for row in draft["replacements"]] == [text, _TORQUE, _ACCEPTED]

    model = Draft(_REPLACEMENT)
    assert not run_job(runtime, None, model)
    with pytest.raises(WorkerStopped):
        run_job(runtime, job_id, model, hooks=stop_after_candidate)
    assert runtime.read_current()["content_origin"] == "source"
    runtime.expire_lease(job_id)
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job_id, None)
    [prompt] = model.prompts
    assert prompt["profile_version"] == HELD_PATCH_PROFILE
    [passage] = prompt["passages"]
    assert (passage["source"], passage["slot"]) == (_SOURCE, 1)
    [saved] = attempt_rows(runtime, job_id)
    _assert_passage_prompt(runtime, job_id, saved, draft_format)
    assert saved["response"] == {"rewrites": [{"slot": 1, "candidates": [_REPLACEMENT] * 3}]}
    current = runtime.read_current()
    assert current["content_origin"] == "canonical", runtime.diagnostics()
    assert current["source_revision_id"] == arguments["expected_source_revision_id"]
    assert [block["text"] for block in current["document"]["blocks"]] == [
        draft["introduction"], _REPLACEMENT, _TORQUE, _ACCEPTED,
    ]
    assert runtime.counters()["source"] == 0
    assert not apply(None).created
    after = all_rows(runtime.repo)
    for table in ("source_fetch_jobs", "canonical_article_revisions", "canonical_article_rewrite_attempts"):
        assert len(after[table]) == len(before[table]) + 1
        assert all(row in after[table] for row in before[table])


def test_held_patch_rejects_future_formats_before_dispatch(runtime):
    arguments = _held_v5(runtime)
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True).job_id
    _set_queued_format(runtime, job_id, "held-passages-v4")
    with pytest.raises(ValueError, match="HELD_REWRITE_STALE"):
        schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    model = Draft(_REPLACEMENT)
    assert run_job(runtime, job_id, model)
    assert source_job(runtime, job_id)["error_code"] == "HELD_PATCH_INVALID"
    assert not attempt_rows(runtime, job_id) and not model.prompts
    assert runtime.read_current()["content_origin"] == "source"


@pytest.mark.parametrize("point", ["before_dispatch", "before_publication"])
def test_held_patch_rechecks_plan_and_ancestor_evidence(runtime, point):
    arguments = _held_v5(runtime, text=_SOURCE)
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True).job_id

    def change_binding(stage):
        if point != stage:
            return
        with runtime.repo.connect() as conn:
            if stage == "before_dispatch":
                conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
                    '{source_bound_rewrite,patch,draft,introduction}', '"This article describes the pump."')
                    WHERE source_fetch_job_id=%s""", (job_id,))
            else:
                conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
                    '{source_bound_rewrite,prior_evidence_hash}',to_jsonb(repeat('0',64)))
                    WHERE source_fetch_job_id=%s""", (arguments["expected_job_id"],))

    change_binding("before_dispatch")
    model = Draft(_REPLACEMENT)
    assert run_job(runtime, job_id, model, hooks=change_binding)
    assert runtime.read_current()["content_origin"] == "source"
    assert source_job(runtime, job_id)["error_code"] == "HELD_REWRITE_STALE"
    assert len(model.prompts) == int(point == "before_publication")


def test_direction_replay_proves_each_rejected_passage_before_correction():
    from test_procedure_rewrite_full import document
    from autodata_ingestion import held_draft
    from autodata_ingestion.workshop_quality import require_workshop_revision

    source = document(
        "Inspect the rear seal of the pump for damage.", _EXTRA_SOURCE,
        "Remove the connector cover.", "Remove the cap.",
    )

    def proposals(*texts):
        return {"rewrites": [{"slot": i, "candidates": [text] * 3} for i, text in enumerate(texts, 1)]}

    reply = {"introduction": "Pump seal inspection and cover removal.", **proposals(
        "Check for damage to the pump's rear left seal.", "Do not inspect the seal for cracks.",
        "Take the cover off the connector and start the engine.", "First, remove the cap.",
    )}
    with pytest.raises(ValueError, match="^REWRITE_DIRECTION_MUTATION$"):
        held_rewrite.render_auto(source, reply, profile_version=HELD_REWRITE_PROFILE)
    patch = held_draft.patch_plan(source, reply)
    assert patch["targets"] == [f"/blocks/{i}/text" for i in range(4)]
    held_rewrite._verify_rejected_targets(source, reply, patch, error_code="REWRITE_DIRECTION_MUTATION")
    with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
        held_draft.resolve_patch(source, {"rewrites": reply["rewrites"]}, patch, publication_scope=True, pooled=True)

    corrected = proposals(
        "Check for damage to the pump's rear seal.", _ACCEPTED,
        "Take the cover off the connector.", "Take off the cap.",
    )
    draft = held_draft.resolve_patch(source, corrected, patch, publication_scope=True, pooled=True)
    candidate = held_rewrite.render_auto(source, draft, profile_version=HELD_PATCH_PROFILE)
    report = require_workshop_revision(source, candidate, uuid4())
    assert report["new_phrases"] == report["phrases"] == 13
    assert report["formatted"] == report["blocks"] == 4

    # A single alternative with a different failure invalidates the entire proof.
    reply["rewrites"][-1]["candidates"][-1] = "Install the cap."
    with pytest.raises(ValueError, match="^HELD_REWRITE_EVIDENCE_INVALID$"):
        held_rewrite._verify_rejected_targets(source, reply, patch, error_code="REWRITE_DIRECTION_MUTATION")


@pytest.mark.parametrize(("first_source", "first_reply", "error_code"), [
    (_EXTRA_SOURCE, "Do not inspect the seal for cracks.", "REWRITE_SAFETY_MUTATION"),
    ("Remove the cap.", "First, remove the cap.", "REWRITE_PROSE_TOO_SIMILAR"),
])
def test_rejected_targets_require_the_recorded_first_error_and_consistent_technical_failure(
        first_source, first_reply, error_code):
    from test_procedure_rewrite_full import document
    from autodata_ingestion import held_draft

    source = document(first_source, "Inspect the connector for corrosion.")
    reply = {
        "introduction": "Seal and connector inspection.",
        "rewrites": [
            {"slot": 1, "candidates": [first_reply] * 3},
            {"slot": 2, "candidates": ["Check for corrosion on the connector at 25 Nm."] * 3},
        ],
    }
    with pytest.raises(ValueError, match=f"^{error_code}$"):
        held_rewrite.render_auto(source, reply, profile_version=HELD_REWRITE_PROFILE)
    patch = held_draft.patch_plan(source, reply)
    assert patch["targets"] == ["/blocks/0/text", "/blocks/1/text"]
    held_rewrite._verify_rejected_targets(source, reply, patch, error_code=error_code)
    with pytest.raises(ValueError, match="^HELD_REWRITE_EVIDENCE_INVALID$"):
        held_rewrite._verify_rejected_targets(source, reply, patch, error_code="REWRITE_TECHNICAL_MUTATION")

    reply["rewrites"][1]["candidates"][1] = "Do not inspect the connector for corrosion."
    with pytest.raises(ValueError, match="^HELD_REWRITE_EVIDENCE_INVALID$"):
        held_rewrite._verify_rejected_targets(source, reply, patch, error_code=error_code)


def _direction_hold(runtime):
    arguments = _held(runtime, extra_passages=(_EXTRA_SOURCE, *_REAR))
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert run_job(runtime, job.job_id, Draft(_PUBLISHED, rear=_WRONG_SIDE))
    prior = source_job(runtime, job.job_id)
    assert prior["error_code"] == "REWRITE_DIRECTION_MUTATION"
    return {**arguments, "expected_job_id": job.job_id}


@pytest.mark.parametrize("corrected", [True, False])
def test_held_patch_requires_correct_directions_in_every_rejected_passage(runtime, corrected):
    arguments = _direction_hold(runtime)
    before = all_rows(runtime.repo)
    assert schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    patch = source_job(runtime, job.job_id)["checkpoint"]["source_bound_rewrite"]["patch"]
    assert patch["targets"] == ["/blocks/0/text", "/blocks/3/text", "/blocks/4/text"]
    assert [row["text"] for row in patch["draft"]["replacements"]] == [_PUBLISHED, _TORQUE, _ACCEPTED, *_REAR]
    model = Draft(_REPLACEMENT, rear=_REAR if corrected else _WRONG_SIDE)
    assert run_job(runtime, job.job_id, model)
    [prompt] = model.prompts
    assert [item["source"] for item in prompt["passages"]] == [_SOURCE, *_REAR]
    assert runtime.counters()["source"] == 0
    current = runtime.read_current()
    if corrected:
        assert current["content_origin"] == "canonical", runtime.diagnostics()
        assert [block["text"] for block in current["document"]["blocks"]] == [
            patch["draft"]["introduction"], _REPLACEMENT, _TORQUE, _ACCEPTED, *_REAR.values(),
        ]
    else:
        assert current["content_origin"] == "source"
        failed = source_job(runtime, job.job_id)
        assert (failed["status"], failed["error_code"]) == ("dead_letter", "REWRITE_UNCHANGED")
    assert not run_job(runtime, job.job_id, model)
    assert len(model.prompts) == 1


def _rejected_patch(runtime, *, text=_REPLACEMENT, legacy=False):
    arguments = _direction_hold(runtime)
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    if legacy:
        _set_queued_format(runtime, job.job_id, "held-passages-v2")
    assert run_job(runtime, job.job_id, Draft(text, rear=_WRONG_SIDE))
    failed = source_job(runtime, job.job_id)
    assert (failed["status"], failed["phase"], failed["error_code"]) == (
        "dead_letter", "validating", "REWRITE_UNCHANGED",
    )
    return {**arguments, "expected_job_id": job.job_id, "edit": True}


@pytest.mark.parametrize("text,proposal,rear,error", [
    (_REPLACEMENT, _SOURCE, _REAR, None),
    (_REPLACEMENT, _SOURCE, _WRONG_SIDE, "REWRITE_UNCHANGED"),
    (_PUBLISHED, _PUBLISHED, _REAR, WORDING_LOW),
    (_PUBLISHED, _REPLACEMENT, _REAR, None),
])
def test_held_edit_repairs_rejected_placeholders_and_wording_overlaps(runtime, text, proposal, rear, error):
    arguments = _rejected_patch(runtime, text=text)
    before = all_rows(runtime.repo)
    assert schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    joined = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert job.created and not joined.created and job.job_id == joined.job_id
    marker = source_job(runtime, job.job_id)["checkpoint"]["source_bound_rewrite"]
    paths = ["/blocks/3/text", "/blocks/4/text"]
    repeated = ["/blocks/0/text"] if text == _PUBLISHED else []
    assert marker["rejected_paths"] == paths
    assert marker.get("wording_paths", []) == repeated
    assert marker["patch"]["targets"] == repeated + paths
    assert marker["rejection_codes"] == {
        path: ["REWRITE_DIRECTION_MUTATION", "REWRITE_UNCHANGED"] for path in paths
    }
    draft = marker["patch"]["draft"]
    assert [row["text"] for row in draft["replacements"]] == [text, _TORQUE, _ACCEPTED, *_REAR]
    model = Draft(proposal, rear=rear)
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job.job_id, model)
    assert not run_job(runtime, job.job_id, model)
    [prompt] = model.prompts
    assert prompt["profile_version"] == HELD_EDIT_PROFILE
    assert [item["source"] for item in prompt["passages"]] == ([_SOURCE] if repeated else []) + list(_REAR)
    for passage in prompt["passages"][len(repeated):]:
        assert "draft" not in passage
        assert any("direction" in hint for hint in passage["previous_checks"])
        assert _WRONG_SIDE[passage["source"]] not in json.dumps(passage)
    assert runtime.counters()["source"] == 0
    current = runtime.read_current()
    assert source_job(runtime, job.job_id)["error_code"] == error
    if error:
        assert current["content_origin"] == "source"
    else:
        assert current["content_origin"] == "canonical"
        assert [block["text"] for block in current["document"]["blocks"]] == [
            draft["introduction"], _REPLACEMENT, _TORQUE, _ACCEPTED, *_REAR.values(),
        ]


def _proposals(*texts):
    return {"rewrites": [{"slot": i, "candidates": [text] * 3} for i, text in enumerate(texts, 1)]}


@pytest.fixture
def failed_mixed_edit():
    from autodata_ingestion import held_draft
    from test_procedure_rewrite_full import document

    source = document(_SOURCE, _EXTRA_SOURCE, "Remove the cap.", "Install the filter on the pump.", _TORQUE_ACTION)
    previous = _proposals(_PUBLISHED, "Install the seal.", "First, remove the cap.", "Remove the filter from the pump.")
    patch = held_draft.patch_plan(source, {"introduction": "Pump and filter service.", **previous})
    codes = {path: set() for path in patch["targets"]}
    draft, rejected = held_draft._select_patch(
        source, previous, patch, published_labels=None, publication_scope=True, pooled=True,
        localize=True, failures_by_path=codes,
    )
    marker = {
        "prior_rewrite_profile": HELD_PATCH_PROFILE, "draft_format": HELD_PASSAGE_FORMAT,
        **held_rewrite._rejected_edit_plan(source, draft, rejected, codes),
    }
    checkpoint = {
        "source_bound_rewrite": marker, "normalized_document": source,
        "normalized_hash": digest_json(source), "rewrite_error_code": "REWRITE_UNCHANGED",
    }
    prior = {
        "checkpoint": checkpoint, "status": "dead_letter", "phase": "validating",
        "error_code": "REWRITE_UNCHANGED", "rewrite_profile_version": HELD_EDIT_PROFILE,
    }
    candidate = {
        "canonical_article_revision_id": uuid4(), "canonical_document": source, "model_metadata": {},
        "status": "building", "review_status": "UNREVIEWED", "published_at": None,
        "rewrite_result_hash": digest_json(source), "validation_report": {}, "validation_hash": digest_json({}),
    }
    attempt = {
        "status": "failed", "error_code": "REWRITE_UNCHANGED",
        "prompt_hash": "f2d4a3ff2eff5a99efbb6f25a150c4731966a2de521ca45ebcd870ea414e86ef",
        "response": _proposals(_PUBLISHED, _ACCEPTED, "First, remove the cap.", "Remove the filter from the pump."),
    }
    cur = Mock()
    cur.execute.return_value.fetchone.return_value = None
    return cur, prior, candidate, attempt


def test_mixed_feedback_keeps_successful_edits_and_only_guides_rejected_slots_from_source(failed_mixed_edit):
    from autodata_ingestion import held_draft, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
    from autodata_ingestion.workshop_quality import require_workshop_revision

    cur, prior, candidate, attempt = failed_mixed_edit
    before = deepcopy((prior, candidate, attempt))
    source = candidate["canonical_document"]
    result = held_rewrite._rejected_patch_binding(cur, prior, candidate, attempt)
    assert set(result) == {"patch"}
    patch = result["patch"]
    assert patch["targets"] == ["/blocks/0/text", "/blocks/2/text", "/blocks/3/text"]
    assert patch["feedback"] == {
        "/blocks/0/text": [],
        "/blocks/2/text": ["REWRITE_PROSE_TOO_SIMILAR", "REWRITE_UNCHANGED"],
        "/blocks/3/text": ["REWRITE_ACTION_MUTATION", "REWRITE_UNCHANGED"],
    }
    assert patch["draft"]["replacements"][1]["text"] == _ACCEPTED
    marker = {"draft_format": HELD_PASSAGE_FORMAT, "patch": held_draft.bind_selection(patch)}
    context = rewrite.rewrite_prompt_context(HELD_FEEDBACK_PROFILE, {"source_bound_rewrite": marker}, None)
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=HELD_FEEDBACK_PROFILE)
    request = json.loads(prompt)
    wording, similar, action = request["passages"]
    assert wording["draft"] == _PUBLISHED and wording["repeated_phrases"]
    assert all("draft" not in row and "repeated_phrases" not in row for row in (similar, action))
    assert any("sentence structure" in hint for hint in similar["previous_checks"])
    assert any("execution order" in hint for hint in action["previous_checks"])
    assert "Remove the filter from the pump." not in prompt and "First, remove the cap." not in prompt
    # Even perfect repairs yield 9/12. Meeting 90% still requires two new phrases.
    assert request["additional_new_phrases_needed"] == 2
    version = auto._auto_prompt_version(
        source, context=context, profile_version=HELD_FEEDBACK_PROFILE, prompt_hash=sha256(prompt.encode()).hexdigest(),
    )
    assert version == request["prompt_version"]
    unsafe = _proposals(_REPLACEMENT, "Take the cap off.", "Remove the filter from the pump.")
    with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
        rewrite.resolve_rewrite_response(source, unsafe, HELD_FEEDBACK_PROFILE, context)
    reply = _proposals(_REPLACEMENT, "Take the cap off.", "Fit the pump filter.")
    selected = rewrite.resolve_rewrite_response(source, reply, HELD_FEEDBACK_PROFILE, context)
    rendered = auto.render_auto(source, selected, profile_version=HELD_FEEDBACK_PROFILE, prompt_version=version)
    assert [block["text"] for block in rendered["blocks"][1:]] == [
        _REPLACEMENT, _ACCEPTED, "Take the cap off.", "Fit the pump filter.", _TORQUE_ACTION,
    ]
    require_workshop_revision(source, rendered, uuid4())
    assert (prior, candidate, attempt) == before


@pytest.mark.parametrize("change,error", [
    ("format", "HELD_PATCH_INVALID"), ("hash", "HELD_REWRITE_EVIDENCE_INVALID"),
    ("review", "HELD_REWRITE_CANDIDATE_INVALID"), ("lost_draft", "HELD_PATCH_INVALID"),
    ("parent", "HELD_REWRITE_EVIDENCE_INVALID"), ("codes", "WORDING_EDIT_UNAVAILABLE"),
    ("resolved", "HELD_REWRITE_EVIDENCE_INVALID"), ("wording", "WORDING_EDIT_NO_TARGETS"),
])
def test_mixed_feedback_requires_verified_failures_and_remaining_overlap(failed_mixed_edit, change, error):
    cur, prior, candidate, attempt = failed_mixed_edit
    marker = prior["checkpoint"]["source_bound_rewrite"]
    if change == "format":
        marker["draft_format"] = "held-passages-v2"
    elif change == "hash":
        attempt["prompt_hash"] = "0" * 64
    elif change == "review":
        cur.execute.return_value.fetchone.return_value = {"decision": "REJECTED"}
    elif change == "lost_draft":
        del marker["patch"]["draft"]
    elif change == "parent":
        marker["prior_rewrite_profile"] = HELD_REWRITE_PROFILE
    elif change == "codes":
        del marker["rejection_codes"]["/blocks/2/text"]
    elif change == "resolved":
        attempt["response"] = _proposals(_PUBLISHED, _ACCEPTED, "Take the cap off.", "Fit the pump filter.")
    else:
        attempt["response"]["rewrites"][0]["candidates"] = [_REPLACEMENT] * 3
    with pytest.raises(ValueError, match=f"^{error}$"):
        held_rewrite._rejected_patch_binding(cur, prior, candidate, attempt)


def test_mixed_held_feedback_revalidates_the_failed_edit_and_publishes_once(runtime):
    arguments = _rejected_patch(runtime, text=_PUBLISHED)
    edit = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    first, second = _REAR
    assert run_job(runtime, edit.job_id, Draft(_PUBLISHED, rear={first: _REAR[first], second: _WRONG_SIDE[second]}))
    assert source_job(runtime, edit.job_id)["error_code"] == "REWRITE_UNCHANGED"
    arguments.update(expected_job_id=edit.job_id, edit=False, feedback=True)
    before = all_rows(runtime.repo)
    assert schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments) is None
    assert all_rows(runtime.repo) == before
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert not schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True).created
    model = Draft(_REPLACEMENT)
    assert run_job(runtime, job.job_id, model)
    [prompt] = model.prompts
    assert [row["source"] for row in prompt["passages"]] == [_SOURCE, second]
    assert prompt["profile_version"] == HELD_FEEDBACK_PROFILE
    assert runtime.read_current()["content_origin"] == "canonical", runtime.diagnostics()
    assert not run_job(runtime, job.job_id, model)
    assert len(attempt_rows(runtime, job.job_id)) == 1


@pytest.mark.parametrize("change", ["legacy", "prompt_hash", "successful_reply", "missing_error"])
def test_held_edit_rejects_unproven_patch_failure(runtime, change):
    arguments = _rejected_patch(runtime, legacy=change == "legacy")
    prior_id = arguments["expected_job_id"]
    [attempt] = attempt_rows(runtime, prior_id)
    with runtime.repo.connect() as conn:
        if change == "prompt_hash":
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET prompt_hash=repeat('0',64)
                WHERE source_fetch_job_id=%s""", (prior_id,))
            conn.execute("""UPDATE canonical_article_revisions SET model_metadata=jsonb_set(model_metadata,
                '{prompt_hash}',to_jsonb(repeat('0',64))) WHERE canonical_article_revision_id=%s""",
                (attempt["canonical_article_revision_id"],))
        elif change == "successful_reply":
            response = attempt["response"]
            for row, text in zip(response["rewrites"][1:], _REAR.values(), strict=True):
                row["candidates"] = [text] * 3
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET response=%s, response_hash=%s
                WHERE source_fetch_job_id=%s""", (Jsonb(response), digest_json(response), prior_id))
        elif change == "missing_error":
            conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint-'rewrite_error_code'
                WHERE source_fetch_job_id=%s""", (prior_id,))
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="HELD_REWRITE_(EVIDENCE|CANDIDATE)_INVALID"):
        schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert all_rows(runtime.repo) == before


def test_held_edit_rechecks_rejected_paths_before_publication(runtime):
    arguments = _rejected_patch(runtime)
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)

    def alter_paths(stage):
        if stage == "before_publication":
            with runtime.repo.connect() as conn:
                conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
                    '{source_bound_rewrite,rejected_paths}', '["/blocks/3/text"]')
                    WHERE source_fetch_job_id=%s""", (job.job_id,))

    model = Draft(_REPLACEMENT)
    assert run_job(runtime, job.job_id, model, hooks=alter_paths)
    assert len(model.prompts) == 1
    assert source_job(runtime, job.job_id)["error_code"]
    assert runtime.read_current()["content_origin"] == "source"


@pytest.mark.parametrize("change", ["different_error", "mixed_errors", "stale_hash", "missing_target"])
def test_held_patch_refuses_unproven_direction_failures(runtime, monkeypatch, change):
    arguments = _direction_hold(runtime)
    [attempt] = attempt_rows(runtime, arguments["expected_job_id"])
    response = attempt["response"]
    if change == "missing_target":
        original = held_rewrite.patch_plan

        def incomplete_patch(source, raw, *, prompt_version):
            patch = original(source, raw, prompt_version=prompt_version)
            patch["targets"].pop()
            return patch

        monkeypatch.setattr(held_rewrite, "patch_plan", incomplete_patch)
    else:
        if change == "different_error":
            response["rewrites"][-2]["candidates"] = [next(iter(_REAR))] * 3
        if change == "mixed_errors":
            response["rewrites"][-1]["candidates"][-1] = next(reversed(_REAR))
        response_hash = "0" * 64 if change == "stale_hash" else digest_json(response)
        with runtime.repo.connect() as conn:
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET response=%s, response_hash=%s
                            WHERE rewrite_attempt_id=%s""", (Jsonb(response), response_hash, attempt["rewrite_attempt_id"]))
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="HELD_REWRITE_EVIDENCE_INVALID"):
        schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert all_rows(runtime.repo) == before


def test_held_patch_can_only_be_scheduled_once(runtime):
    arguments = _held_v5(runtime)
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True).job_id
    with pytest.raises(ProfileRefreshRequired):
        refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="Wrong lane.",
                            rewrite_profile_version=HELD_PATCH_PROFILE)
    with pytest.raises(ValueError, match="HELD_REWRITE_BUSY"):
        refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="Conflicting refresh.")
    model = Draft(_PUBLISHED)
    assert run_job(runtime, job_id, model)
    assert source_job(runtime, job_id)["error_code"] == WORDING_LOW
    joined = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
    assert not joined.created and joined.job_id == job_id
    with pytest.raises(ValueError, match="HELD_REWRITE_STALE"):
        schedule_held_rewrite(runtime.repo, runtime.article_id, **{**arguments, "expected_job_id": job_id}, apply=True)
    assert not run_job(runtime, job_id, model)
    assert runtime.read_current()["content_origin"] == "source" and len(model.prompts) == 1
