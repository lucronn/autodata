"""Recover a legacy held patch using only its proven, scope-preserving alternatives."""

import json
from uuid import uuid4

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_PATCH_PROFILE, HELD_REWRITE_PROFILE, NORMALIZATION_VERSION,
)
from autodata_ingestion.held_rewrite import schedule_held_rewrite
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.retained_held_patch import CHECKPOINT, _numbered_step, recover_held_patch
from autodata_ingestion.source_job_persistence import ensure_article_job
from autodata_ingestion.workshop_quality import WORDING_LOW
from lifecycle_support import fresh_database, runtime
from test_first_draft_recovery_worker import scope_fixture_article
from test_held_rewrite import Draft, _first_draft
from test_published_rewrite import (
    _PUBLISHED, _REPLACEMENT, _SOURCE, _TORQUE, _reply, _saved_publication, _set_queued_format,
)
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import WorkerStopped, source_job
from test_source_revision_reprojection import all_rows


_REFERRAL = "Relief valve on the housing of the pump » Remove — Valve Removal Procedure"
_PRIOR = "Take the pump housing's relief valve off as described in Valve Removal Procedure."
_OMITTED = "Take the relief valve off the pump housing."
_INTRO = "This procedure describes pump cover removal."


class ReferralDraft:
    _model = OPENAI_MODEL

    def complete_json(self, prompt):
        request = json.loads(prompt)
        if "slots" in request:
            return _reply(request, _PUBLISHED, extra={_REFERRAL: _PRIOR})
        assert [item["source"] for item in request["passages"]] == [_SOURCE, _REFERRAL]
        held = request["profile_version"] == HELD_REWRITE_PROFILE
        texts = (_PUBLISHED, _PRIOR) if held else (_REPLACEMENT, _OMITTED)
        reply = {"rewrites": [
            {"slot": slot, "candidates": [text] * 3} for slot, text in enumerate(texts, 1)
        ]}
        if held:
            reply["introduction"] = _INTRO
        return reply


def _held_patch(runtime, *, legacy=True):
    scope_fixture_article(runtime)
    runtime.servers["bankone"].body(f"<p>{_SOURCE}</p><p>{_TORQUE}</p><p>{_REFERRAL}</p>".encode())
    job = ensure_article_job(
        runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    )
    assert run_job(runtime, job.job_id, ReferralDraft(), registry=runtime.registry)
    arguments = {
        "expected_job_id": job.job_id, "expected_source_revision_id": runtime.read_current()["source_revision_id"],
        "actor": "fixture", "reason": "Restore the named valve removal procedure.",
    }
    for profile in (HELD_REWRITE_PROFILE, HELD_PATCH_PROFILE):
        assert source_job(runtime, job.job_id)["error_code"] == WORDING_LOW
        job = schedule_held_rewrite(runtime.repo, runtime.article_id, **arguments, apply=True)
        if legacy and profile == HELD_PATCH_PROFILE:
            # Replay the original V6 ranking that preferred fewer shared phrases over a complete referral.
            with runtime.repo.connect() as conn:
                conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint #- '{source_bound_rewrite,draft_format}'
                                WHERE source_fetch_job_id=%s""", (job.job_id,))
        assert run_job(runtime, job.job_id, ReferralDraft())
        arguments["expected_job_id"] = job.job_id
    if not legacy:
        return arguments
    rejected = source_job(runtime, job.job_id)
    assert rejected["rewrite_profile_version"] == HELD_PATCH_PROFILE
    assert (rejected["phase"], rejected["error_code"]) == ("publishing", "REWRITE_CLAUSE_MUTATION")
    assert runtime.read_current()["content_origin"] == "source"
    [attempt] = attempt_rows(runtime, job.job_id)
    assert attempt["response"]["rewrites"][1]["candidates"] == [_OMITTED] * 3
    runtime.reset_counters()
    return arguments


def test_new_held_patch_keeps_service_reference_despite_better_scoring_omissions(runtime):
    args = _held_patch(runtime, legacy=False)
    job = source_job(runtime, args["expected_job_id"])
    assert job["status"] == "completed"
    current = runtime.read_current()
    assert current["content_origin"] == "canonical"
    assert [row["text"] for row in current["document"]["blocks"]] == [_INTRO, _REPLACEMENT, _TORQUE, _PRIOR]


def test_recover_held_patch_restores_only_the_missing_referral_without_dispatch(runtime, tmp_path, capsys):
    from automatic_article_refresh import main

    args = _held_patch(runtime)
    before = all_rows(runtime.repo)
    preview = recover_held_patch(runtime.repo, runtime.article_id, **args)
    assert preview["revision_id"] is None and preview["new_model_dispatches"] == 0
    assert preview["paths"] == ["/blocks/2/text"]
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps([{
        "canonical_article_id": str(runtime.article_id),
        "expected_source_revision_id": str(args["expected_source_revision_id"]),
    }]))
    command = [
        "--selection", str(selection), "--actor", args["actor"], "--reason", args["reason"],
        "--recover-held-patch-from", str(args["expected_job_id"]),
    ]
    assert main(command, repo=runtime.repo) == 0
    item, = json.loads(capsys.readouterr().out)["items"]
    assert item["action"] == "would_recover" and item["repaired_document_hash"] == preview["repaired_document_hash"]
    with pytest.raises(SystemExit):
        main([*command, "--apply"], repo=runtime.repo)
    assert all_rows(runtime.repo) == before
    for wrong_hash in (None, "0" * 64):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            recover_held_patch(runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash=wrong_hash)
        assert all_rows(runtime.repo) == before

    def interrupt(stage):
        assert stage == "inside_publication"
        assert runtime.read_current()["content_origin"] == "source"
        raise WorkerStopped

    args.update(apply=True, expected_repaired_hash=preview["repaired_document_hash"])
    with pytest.raises(WorkerStopped):
        recover_held_patch(runtime.repo, runtime.article_id, **args, hooks=interrupt)
    assert all_rows(runtime.repo) == before
    assert main([*command, "--apply", "--expected-repaired-hash", item["repaired_document_hash"]], repo=runtime.repo) == 0
    result, = json.loads(capsys.readouterr().out)["items"]
    assert result["action"] == "published"
    current = runtime.read_current()
    assert current["content_origin"] == "canonical"
    assert current["source_revision_id"] == args["expected_source_revision_id"]
    assert result["revision_id"] == str(current["canonical_revision_id"])
    assert result["repaired_document_hash"] == preview["repaired_document_hash"]
    assert result["new_model_dispatches"] == 0
    assert [row["text"] for row in current["document"]["blocks"]] == [_INTRO, _REPLACEMENT, _TORQUE, _PRIOR]
    job = source_job(runtime, current["job_id"])
    rejected = source_job(runtime, args["expected_job_id"])
    proof = job["checkpoint"][CHECKPOINT]["evidence"]
    assert proof["prior_job_id"] == str(args["expected_job_id"])
    assert proof["prior_revision_id"] == rejected["checkpoint"]["candidate_revision_id"]
    assert proof["repaired_document_hash"] == preview["repaired_document_hash"]
    assert proof["paths"] == preview["paths"] and proof["new_model_dispatches"] == 0
    assert not job["checkpoint"]["workshop_quality"]["below_minimum"]
    after = all_rows(runtime.repo)
    for table in ("canonical_article_source_revisions", "canonical_article_source_observations",
                  "canonical_article_rewrite_attempts", "source_snapshots", "source_artifacts"):
        assert after[table] == before[table]
    for table in ("canonical_article_revisions", "publication_events", "source_fetch_jobs"):
        assert len(after[table]) == len(before[table]) + 1
        assert all(row in after[table] for row in before[table])
    assert all(runtime.counters()[key] == 0 for key in ("source", "asset", "model"))


def test_recover_held_patch_rechecks_owner_and_provenance_on_apply(runtime):
    args = _held_patch(runtime)
    preview = recover_held_patch(runtime.repo, runtime.article_id, **args)
    args.update(apply=True, expected_repaired_hash=preview["repaired_document_hash"])
    before = all_rows(runtime.repo)
    for key in ("expected_job_id", "expected_source_revision_id"):
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_STALE$"):
            recover_held_patch(runtime.repo, runtime.article_id, **{**args, key: uuid4()})
        assert all_rows(runtime.repo) == before
    with runtime.repo.connect() as conn:
        conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
                        '{source_bound_rewrite,prior_evidence_hash}',to_jsonb(repeat('0',64)))
                        WHERE source_fetch_job_id=%s""", (args["expected_job_id"],))
    forged = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        recover_held_patch(runtime.repo, runtime.article_id, **args)
    assert all_rows(runtime.repo) == forged
    assert runtime.read_current()["content_origin"] == "source"
    assert runtime.counters()["model"] == 0


_COMPACT = {
    "Remove the rear lefthand cover from the housing.": "Take off the housing's rear left cover.",
    "Install the rear righthand seal on the housing.": "Fit the housing's rear right seal.",
}


def _compact_side_patch(runtime, *, swapped=False):
    # The old guard recognized only the rear axis in the original wording.
    preserved = {
        source: text.replace("left", "lefthand").replace("right", "righthand")
        for source, text in _COMPACT.items()
    }
    with auto.legacy_direction_spelling():
        first, source_id = _first_draft(runtime, Draft(_PUBLISHED, rear=preserved), _COMPACT)
        assert source_job(runtime, first)["error_code"] == WORDING_LOW
        args = {
            "expected_job_id": first, "expected_source_revision_id": source_id,
            "actor": "fixture", "reason": "Check the original side designations.",
        }
        held = schedule_held_rewrite(runtime.repo, runtime.article_id, **args, apply=True)
        assert run_job(runtime, held.job_id, Draft(_PUBLISHED, rear=_COMPACT))
        assert source_job(runtime, held.job_id)["error_code"] == "REWRITE_DIRECTION_MUTATION"
        args["expected_job_id"] = held.job_id
        patch = schedule_held_rewrite(runtime.repo, runtime.article_id, **args, apply=True)
        _set_queued_format(runtime, patch.job_id, "held-passages-v2")
        choices = _COMPACT
        if swapped:
            choices = {source: text.replace("right", "left") for source, text in _COMPACT.items()}
        assert run_job(runtime, patch.job_id, Draft(_REPLACEMENT, rear=choices))
    job = source_job(runtime, patch.job_id)
    assert job["rewrite_profile_version"] == HELD_PATCH_PROFILE
    assert (job["status"], job["phase"], job["error_code"]) == ("dead_letter", "validating", "REWRITE_UNCHANGED")
    assert runtime.read_current()["content_origin"] == "source"
    runtime.reset_counters()
    return {**args, "expected_job_id": patch.job_id}


def test_recover_compact_sides_replays_both_failed_drafts_without_dispatch(runtime):
    args = _compact_side_patch(runtime)
    [attempt] = attempt_rows(runtime, args["expected_job_id"])
    before = all_rows(runtime.repo)
    preview = recover_held_patch(runtime.repo, runtime.article_id, **args)
    assert preview["revision_id"] is None and preview["paths"] == ["/blocks/2/text", "/blocks/3/text"]
    assert all_rows(runtime.repo) == before
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        recover_held_patch(runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash="0" * 64)
    assert all_rows(runtime.repo) == before

    result = recover_held_patch(
        runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash=preview["repaired_document_hash"],
    )
    current = runtime.read_current()
    assert result == {**preview, "revision_id": str(current["canonical_revision_id"])}
    assert current["content_origin"] == "canonical"
    assert current["source_revision_id"] == args["expected_source_revision_id"]
    assert [row["text"] for row in current["document"]["blocks"]] == [_INTRO, _REPLACEMENT, _TORQUE, *_COMPACT.values()]
    checkpoint = source_job(runtime, current["job_id"])["checkpoint"]
    proof = checkpoint[CHECKPOINT]["evidence"]
    assert proof["prior_error_code"] == "REWRITE_UNCHANGED" and proof["paths"] == preview["paths"]
    assert proof["archived_attempt"]["response_hash"] == attempt["response_hash"]
    assert not checkpoint["workshop_quality"]["below_minimum"]
    revision, saved, reply = _saved_publication(runtime, current["source_revision_id"])
    assert revision["canonical_document"] == current["document"] and saved == attempt
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _TORQUE, *_COMPACT.values()]
    assert all_rows(runtime.repo)["canonical_article_rewrite_attempts"] == before["canonical_article_rewrite_attempts"]
    assert result["new_model_dispatches"] == 0 and runtime.counters()["model"] == 0


@pytest.mark.parametrize("change", ["swapped_side", "response_hash"])
def test_recover_compact_sides_rejects_changed_side_or_evidence(runtime, change):
    args = _compact_side_patch(runtime, swapped=change == "swapped_side")
    if change == "response_hash":
        preview = recover_held_patch(runtime.repo, runtime.article_id, **args)
        args.update(apply=True, expected_repaired_hash=preview["repaired_document_hash"])
        with runtime.repo.connect() as conn:
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('0',64)
                            WHERE source_fetch_job_id=%s""", (args["expected_job_id"],))
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        recover_held_patch(runtime.repo, runtime.article_id, **args)
    assert all_rows(runtime.repo) == before
    assert runtime.read_current()["content_origin"] == "source"
    assert runtime.counters()["model"] == 0


@pytest.mark.parametrize("original", [
    "Ball Joint Nut (5) » Remove and discard",
    "Ball Joint Nut (5) » Install and tighten to 40 N·m",
    "Tie Rod End Bolt (8) » Remove — Tie Rod Removal",
    "Ball Joint Nut (2) @ Control Arm (5) » Remove",
    "Position the left front lower control arm (3) on the vehicle.",
    "Position the rear upper control arm (3) on the vehicle before tightening.",
])
def test_numbered_step_leaves_additional_instructions_and_qualifiers_alone(original):
    assert _numbered_step(original) is None


def test_held_numbered_steps_replay_only_the_identified_parts(runtime):
    drafts = {
        "Ball Joint Bolt (8) » Remove": "Remove the ball joint bolt (8).",
        "Position the rear upper control arm (3) on the vehicle.": (
            "Put the rear upper control arm (3) in place on the vehicle."
        ),
        "Ball Joint Bolt (8) » Install and Tighten": "Install the ball joint bolt (8), then tighten it.",
    }
    model = Draft(_REPLACEMENT, rear=drafts)
    first, source_id = _first_draft(runtime, model, drafts)
    args = {
        "expected_job_id": first, "expected_source_revision_id": source_id,
        "actor": "fixture", "reason": "Clarify numbered component instructions.",
    }
    for mode in ({}, {}, {"edit": True}, {"feedback": True}):
        previous = source_job(runtime, args["expected_job_id"])
        assert previous["error_code"] == WORDING_LOW
        job = schedule_held_rewrite(runtime.repo, runtime.article_id, **args, **mode, apply=True)
        assert run_job(runtime, job.job_id, model)
        args["expected_job_id"] = job.job_id

    assert source_job(runtime, job.job_id)["error_code"] == WORDING_LOW
    before = all_rows(runtime.repo)
    preview = recover_held_patch(runtime.repo, runtime.article_id, **args)
    assert len(preview["paths"]) == 3 and preview["new_model_dispatches"] == 0
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        recover_held_patch(runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash="0" * 64)
    assert all_rows(runtime.repo) == before
    result = recover_held_patch(
        runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash=preview["repaired_document_hash"],
    )
    current = runtime.read_current()
    assert result == {**preview, "revision_id": str(current["canonical_revision_id"])}
    assert current["content_origin"] == "canonical"
    assert [row["text"] for row in current["document"]["blocks"]] == [
        _INTRO, _REPLACEMENT, _TORQUE, "Remove bolt (8) for this ball joint.",
        "Place the upper rear control arm (3) in position on your vehicle.",
        "Install bolt (8) for this ball joint and tighten it.",
    ]
    checkpoint = source_job(runtime, current["job_id"])["checkpoint"]
    assert not checkpoint["workshop_quality"]["below_minimum"]
    assert checkpoint[CHECKPOINT]["evidence"]["prior_error_code"] == WORDING_LOW
    revision, saved, reply = _saved_publication(runtime, source_id)
    assert revision["canonical_document"] == current["document"]
    assert [row["text"] for row in reply["replacements"]] == [b["text"] for b in current["document"]["blocks"][1:]]
    assert saved == attempt_rows(runtime, job.job_id)[0]
    assert all_rows(runtime.repo)["canonical_article_rewrite_attempts"] == before["canonical_article_rewrite_attempts"]
