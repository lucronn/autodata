"""A verified wording hold can receive one focused edit for the remaining overlaps."""

import json
from uuid import uuid4

import pytest

from autodata_ingestion.article_lifecycle_types import (
    HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE, PUBLISHED_CORRECTION_PROFILE, PUBLISHED_EDIT_PROFILE,
    PUBLISHED_FEEDBACK_PROFILE,
)
from autodata_ingestion.held_rewrite import schedule_held_rewrite
from autodata_ingestion.published_rewrite import schedule_published_rewrite
from autodata_ingestion.workshop_quality import WORDING_LOW
from lifecycle_support import fresh_database, runtime
from test_held_rewrite import Draft, _held_v5
from test_published_rewrite import (
    _ACCEPTED, _PUBLISHED, _REPLACEMENT, _SOURCE, _TORQUE, _saved_publication, _schedule, _served, _terra,
    correction_arguments, published,
)
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import WorkerStopped, source_job, stop_after_candidate
from test_source_revision_reprojection import all_rows


def test_fixed_phrases_that_make_the_threshold_impossible_skip_the_model():
    from autodata_ingestion.phrase_edit import _remaining_edits
    from test_procedure_rewrite_full import document

    source = document("Remove the bolts and the oil pump screen and pickup tube.", "Inspect the seal for cracks.")
    with pytest.raises(ValueError, match="HELD_REWRITE_FIXED_WORDING"):
        _remaining_edits(source, {}, {}, {}, None)


def _reply(text):
    return {"rewrites": [{"slot": 1, "candidates": [text] * 3}]}


@pytest.fixture
def publication_edit(runtime, correction_arguments):
    job_id = _schedule(runtime, correction_arguments).job_id
    model = _terra(runtime, profile=PUBLISHED_CORRECTION_PROFILE, respond=lambda prompt: _reply(_PUBLISHED))
    assert run_job(runtime, job_id, model)
    assert source_job(runtime, job_id)["error_code"] == WORDING_LOW
    return {**correction_arguments, "correct": False, "edit": True, "expected_job_id": job_id}


@pytest.fixture
def source_edit(runtime):
    arguments = _held_v5(runtime)
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, apply=True, **arguments).job_id
    assert run_job(runtime, job_id, Draft(_PUBLISHED))
    assert source_job(runtime, job_id)["error_code"] == WORDING_LOW
    return {**arguments, "edit": True, "expected_job_id": job_id}


def _check_prompt(prompt, profile):
    assert prompt["profile_version"] == profile
    [passage] = prompt["passages"]
    assert (passage["source"], passage["slot"]) == (_SOURCE, 1)
    assert passage["draft"] != _REPLACEMENT
    assert passage["repeated_phrases"]
    for phrase in passage["repeated_phrases"]:
        assert phrase in _SOURCE.lower() and phrase in passage["draft"].lower()
    assert _TORQUE not in json.dumps(prompt, ensure_ascii=False)
    assert _ACCEPTED not in json.dumps(prompt, ensure_ascii=False)


def test_published_edit_preserves_the_reader_and_resumes_once(runtime, publication_edit, tmp_path, capsys):
    from automatic_article_refresh import main

    prior = _served(runtime)
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps([{
        "canonical_article_id": str(runtime.article_id),
        "expected_source_revision_id": str(publication_edit["expected_source_revision_id"]),
    }]))
    args = [
        "--selection", str(selection), "--actor", publication_edit["actor"], "--reason", publication_edit["reason"],
        "--edit-published-from", str(publication_edit["expected_job_id"]),
        "--expected-published-revision-id", str(publication_edit["expected_published_revision_id"]),
    ]
    before = all_rows(runtime.repo)
    assert main(args, repo=runtime.repo) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["action"] == "would_edit"
    assert all_rows(runtime.repo) == before
    assert main([*args, "--apply"], repo=runtime.repo) == 0
    [scheduled] = json.loads(capsys.readouterr().out)["items"]
    joined = _schedule(runtime, publication_edit)
    job_id = joined.job_id
    assert scheduled["action"] == "scheduled" and str(job_id) == scheduled["job_id"] and not joined.created

    def respond(prompt):
        _check_prompt(prompt, PUBLISHED_EDIT_PROFILE)
        return _reply(_REPLACEMENT)

    model = _terra(runtime, profile=PUBLISHED_EDIT_PROFILE, respond=respond)
    assert not run_job(runtime, None, model)
    with pytest.raises(WorkerStopped):
        run_job(runtime, job_id, model, hooks=stop_after_candidate)
    assert _served(runtime) == prior
    runtime.expire_lease(job_id)
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job_id, None)
    current = _served(runtime)
    [attempt] = attempt_rows(runtime, job_id)
    assert current["canonical_revision_id"] == attempt["canonical_article_revision_id"]
    assert current["source_revision_id"] == prior["source_revision_id"] and current["images"] == prior["images"]
    assert current["quality"]["phrases"] == current["quality"]["new_phrases"] == 3
    revision, saved, reply = _saved_publication(runtime, prior["source_revision_id"])
    assert revision["canonical_document"] == current["document"] and saved == attempt
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _TORQUE]
    assert not _schedule(runtime, publication_edit).created
    assert not run_job(runtime, job_id, model)
    assert runtime.counters()["model"] == 3


def test_held_edit_keeps_accepted_steps_and_technical_values(runtime, source_edit):
    before = all_rows(runtime.repo)
    assert schedule_held_rewrite(runtime.repo, runtime.article_id, **source_edit) is None
    assert all_rows(runtime.repo) == before
    job = schedule_held_rewrite(runtime.repo, runtime.article_id, apply=True, **source_edit)
    joined = schedule_held_rewrite(runtime.repo, runtime.article_id, apply=True, **source_edit)
    assert job.created and not joined.created and joined.job_id == job.job_id
    model = Draft(_REPLACEMENT)
    assert not run_job(runtime, None, model)
    with pytest.raises(WorkerStopped):
        run_job(runtime, job.job_id, model, hooks=stop_after_candidate)
    assert runtime.read_current()["content_origin"] == "source"
    runtime.expire_lease(job.job_id)
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job.job_id, None)
    [prompt] = model.prompts
    _check_prompt(prompt, HELD_EDIT_PROFILE)
    current = runtime.read_current()
    assert current["content_origin"] == "canonical", runtime.diagnostics()
    assert [block["text"] for block in current["document"]["blocks"][1:]] == [_REPLACEMENT, _TORQUE, _ACCEPTED]
    assert not run_job(runtime, job.job_id, model)
    assert len(attempt_rows(runtime, job.job_id)) == 1


def test_publication_edit_rejects_wrong_job_and_tampered_ancestor(runtime, publication_edit):
    prior = _served(runtime)
    with pytest.raises(ValueError, match="PUBLISHED_REWRITE_STALE"):
        _schedule(runtime, {**publication_edit, "expected_job_id": uuid4()})
    job_id = _schedule(runtime, publication_edit).job_id
    with runtime.repo.connect() as conn:
        conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
            '{source_bound_rewrite,correction_evidence_hash}',to_jsonb(repeat('0',64)))
            WHERE source_fetch_job_id=%s""", (publication_edit["expected_job_id"],))
    model = _terra(runtime, profile=PUBLISHED_EDIT_PROFILE)
    assert run_job(runtime, job_id, model)
    assert not attempt_rows(runtime, job_id) and _served(runtime) == prior


def test_publication_edit_cannot_replace_a_technical_detail(runtime, publication_edit):
    prior = _served(runtime)
    job_id = _schedule(runtime, publication_edit).job_id
    model = _terra(runtime, profile=PUBLISHED_EDIT_PROFILE, respond=lambda prompt: _reply("Take off the 28 mm cover."))
    assert run_job(runtime, job_id, model)
    assert source_job(runtime, job_id)["error_code"]
    assert _served(runtime) == prior and len(attempt_rows(runtime, job_id)) == 1
    assert not run_job(runtime, job_id, model)


def test_held_edit_rechecks_the_earlier_reply_before_publication(runtime, source_edit):
    job_id = schedule_held_rewrite(runtime.repo, runtime.article_id, apply=True, **source_edit).job_id
    marker = source_job(runtime, source_edit["expected_job_id"])["checkpoint"]["source_bound_rewrite"]

    def invalidate(stage):
        if stage == "before_publication":
            with runtime.repo.connect() as conn:
                conn.execute("""UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('0',64)
                    WHERE source_fetch_job_id=%s""", (marker["prior_job_id"],))

    model = Draft(_REPLACEMENT)
    assert run_job(runtime, job_id, model, hooks=invalidate)
    assert len(model.prompts) == 1
    assert runtime.read_current()["content_origin"] == "source"
    assert source_job(runtime, job_id)["error_code"]


def test_held_edit_refuses_an_oversize_prompt_before_reservation(runtime, source_edit, monkeypatch):
    from autodata_ingestion import phrase_edit

    monkeypatch.setattr(phrase_edit, "build_edit_prompt", lambda *args, **kwargs: "é" * (101 * 1024))
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="REWRITE_INPUT_LIMIT"):
        schedule_held_rewrite(runtime.repo, runtime.article_id, apply=True, **source_edit)
    assert all_rows(runtime.repo) == before


@pytest.fixture(params=["held", "published"])
def wording_feedback(request, runtime):
    published_edit = request.param == "published"
    parent = request.getfixturevalue("publication_edit" if published_edit else "source_edit")
    schedule = schedule_published_rewrite if published_edit else schedule_held_rewrite
    profile = PUBLISHED_EDIT_PROFILE if published_edit else HELD_EDIT_PROFILE
    job = schedule(runtime.repo, runtime.article_id, apply=True, **parent)
    model = _terra(runtime, profile=profile, respond=lambda prompt: _reply(_PUBLISHED))
    assert run_job(runtime, job.job_id, model)
    assert source_job(runtime, job.job_id)["error_code"] == WORDING_LOW
    return schedule, {**parent, "edit": False, "feedback": True, "expected_job_id": job.job_id}


def test_feedback_pins_the_held_edit_and_resumes_one_explicit_attempt(runtime, wording_feedback, tmp_path, capsys):
    from automatic_article_refresh import main

    schedule, arguments = wording_feedback
    prior = runtime.read_current()
    selection = tmp_path / "one.json"
    selection.write_text(json.dumps([{
        "canonical_article_id": str(runtime.article_id),
        "expected_source_revision_id": str(arguments["expected_source_revision_id"]),
    }]))
    published_edit = schedule == schedule_published_rewrite
    mode = "--feedback-published-from" if published_edit else "--feedback-held-from"
    args = ["--selection", str(selection), "--actor", arguments["actor"], "--reason", arguments["reason"],
            mode, str(arguments["expected_job_id"])]
    if published_edit:
        args.extend(["--expected-published-revision-id", str(arguments["expected_published_revision_id"])])
    before = all_rows(runtime.repo)
    assert main(args, repo=runtime.repo) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["action"] == "would_refine"
    assert before == all_rows(runtime.repo)
    assert main([*args, "--apply"], repo=runtime.repo) == 0
    [scheduled] = json.loads(capsys.readouterr().out)["items"]
    job = schedule(runtime.repo, runtime.article_id, apply=True, **arguments)
    assert not job.created and scheduled["job_id"] == str(job.job_id)
    profile = PUBLISHED_FEEDBACK_PROFILE if published_edit else HELD_FEEDBACK_PROFILE

    def respond(prompt):
        _check_prompt(prompt, profile)
        assert prompt["additional_new_phrases_needed"] > 0
        [passage] = prompt["passages"]
        assert passage["avoid"] and "previous_checks" in passage
        return _reply(_REPLACEMENT)

    model = _terra(runtime, profile=profile, respond=respond)
    assert not run_job(runtime, None, model)
    with pytest.raises(WorkerStopped):
        run_job(runtime, job.job_id, model, hooks=stop_after_candidate)
    assert runtime.read_current()["document"] == prior["document"]
    runtime.expire_lease(job.job_id)
    assert not run_job(runtime, None, model)
    assert run_job(runtime, job.job_id, None)
    current = runtime.read_current()
    assert current["content_origin"] == "canonical", runtime.diagnostics()
    assert current["document"]["blocks"][1]["text"] == _REPLACEMENT
    assert len(attempt_rows(runtime, job.job_id)) == 1
    assert not run_job(runtime, job.job_id, model)
    if published_edit:
        revision, saved, reply = _saved_publication(runtime, arguments["expected_source_revision_id"])
        assert revision["canonical_document"] == current["document"]
        assert saved["profile_version"] == profile and reply["replacements"][0]["text"] == _REPLACEMENT


def test_feedback_rechecks_parent_and_rejects_admission_conflicts(runtime, wording_feedback):
    schedule, arguments = wording_feedback
    prior = runtime.read_current()
    with pytest.raises(ValueError, match="REWRITE_STALE"):
        schedule(runtime.repo, runtime.article_id, apply=True, **{**arguments, "edit": True})
    with pytest.raises(ValueError, match="REWRITE_STALE"):
        schedule(runtime.repo, runtime.article_id, apply=True, **{**arguments, "expected_job_id": uuid4()})
    job = schedule(runtime.repo, runtime.article_id, apply=True, **arguments)
    with runtime.repo.connect() as conn:
        conn.execute("""UPDATE canonical_article_rewrite_attempts SET prompt_hash=repeat('0',64)
            WHERE source_fetch_job_id=%s""", (arguments["expected_job_id"],))
    assert run_job(runtime, job.job_id, Draft(_REPLACEMENT))
    assert not attempt_rows(runtime, job.job_id)
    assert runtime.read_current()["document"] == prior["document"]


def test_feedback_cannot_repeat_or_weaken_a_protected_value(runtime, wording_feedback):
    schedule, arguments = wording_feedback
    prior = runtime.read_current()
    job = schedule(runtime.repo, runtime.article_id, apply=True, **arguments)
    profile = PUBLISHED_FEEDBACK_PROFILE if schedule == schedule_published_rewrite else HELD_FEEDBACK_PROFILE
    model = _terra(runtime, profile=profile, respond=lambda prompt: _reply("Remove the 28 mm cover."))
    assert run_job(runtime, job.job_id, model)
    assert source_job(runtime, job.job_id)["error_code"] == WORDING_LOW
    assert len(attempt_rows(runtime, job.job_id)) == 1
    assert runtime.read_current()["document"] == prior["document"]
    joined = schedule(runtime.repo, runtime.article_id, apply=True, **arguments)
    assert not joined.created and joined.job_id == job.job_id
    with pytest.raises(ValueError, match="REWRITE_STALE"):
        schedule(runtime.repo, runtime.article_id, apply=True, **{**arguments, "expected_job_id": job.job_id})
