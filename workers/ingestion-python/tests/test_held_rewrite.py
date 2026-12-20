"""One explicit Terra rewrite from a held article, through the actual publication worker."""

from concurrent.futures import ThreadPoolExecutor
import json
from uuid import uuid4

import pytest

from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_REWRITE_PROFILE, NORMALIZATION_VERSION,
)
from autodata_ingestion.held_rewrite import schedule_held_rewrite
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.source_job_persistence import (
    ProfileRefreshRequired, claim_source_job, ensure_article_job, refresh_article_job, schedule_source_bound_rewrite,
)
from autodata_ingestion.workshop_quality import WORDING_LOW
from lifecycle_support import fresh_database, runtime, seed_snapshot
from test_first_draft_recovery_worker import scope_fixture_article
from test_published_rewrite import _PUBLISHED, _REPLACEMENT, _SOURCE, _TORQUE, _reply
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import WorkerStopped, schedule, source_job, stop_after_candidate
from test_source_revision_reprojection import all_rows


class Draft:
    _model = OPENAI_MODEL

    def __init__(self, text):
        self.text = text
        self.prompts = []

    def complete_json(self, prompt):
        payload = json.loads(prompt)
        self.prompts.append(payload)
        if "slots" in payload:
            return _reply(payload, self.text)
        [item] = payload.get("passages") or payload["statements"]
        assert item.get("source", item.get("statement")) == _SOURCE
        reply = {"rewrites": [{"slot": item["slot"], "candidates": [self.text] * 3}]}
        if payload.get("profile_version") == HELD_REWRITE_PROFILE:
            reply["introduction"] = "This procedure describes pump cover removal."
        return reply


def _held(runtime, kind="first"):
    scope_fixture_article(runtime)
    runtime.servers["bankone"].body(f"<p>{_SOURCE}</p><p>{_TORQUE}</p>".encode())
    job_id = ensure_article_job(
        runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    ).job_id
    draft = Draft(_PUBLISHED if kind == "first" else "Install the cover on the pump.")
    assert run_job(runtime, job_id, draft, registry=runtime.registry)
    source_id = runtime.read_current()["source_revision_id"]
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
