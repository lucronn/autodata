"""Recover a legacy held patch using only its proven, scope-preserving alternatives."""

from copy import deepcopy
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_EDIT_PROFILE, HELD_PASSAGE_FORMAT, HELD_PATCH_PROFILE, HELD_REWRITE_PROFILE,
    NORMALIZATION_VERSION,
)
from autodata_ingestion.authored_procedure_scope import require_authored_procedure_scope
from autodata_ingestion.held_rewrite import schedule_held_rewrite
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.procedure_rewrite_diagnostic_recovery import diagnostic_answer_labels, recast_unit_referral
from autodata_ingestion.retained_held_patch import (
    CHECKPOINT, _check_recovered_document, _numbered_step, _recast_held_steps, _recover_model_legend,
    recover_held_patch,
)
from autodata_ingestion.source_job_persistence import ensure_article_job
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from lifecycle_support import fresh_database, runtime
from test_first_draft_recovery_worker import scope_fixture_article
from test_held_rewrite import Draft, _first_draft
from test_procedure_rewrite_full import document, response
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
                conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint
                                    #- '{source_bound_rewrite,draft_format}'
                                    #- '{source_bound_rewrite,patch,selection}'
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


def _model_legend_edit(*, short=False):
    labels = ["8 - F-Series.", "4 - Bronco.", "6 - E-Series."]
    inspection = "Inspect the seal for cracks."
    steps = [_SOURCE, inspection] * (1 if short else 2)
    source = document("figure", labels[0], *steps, labels[1], *steps, labels[2], *steps)
    image = source["blocks"][0]
    del image["text"]
    image.update(type="image", status="available", storage_key="fixture/legend.png", content_sha256="a" * 64)
    approved = {_SOURCE: _REPLACEMENT, inspection: "Check for cracks in the seal."}
    rows = [
        held_draft._row(slot, approved.get(slot["text"], slot["text"]))
        for slot in held_draft._plan(source)["slots"]
    ]
    draft = {"introduction": "Pump cover removal and seal inspection.", "replacements": rows}
    targets = [row["path"] for row in rows if row["text"] in labels]
    marker = {
        "patch": {"draft": draft, "targets": targets}, "draft_format": HELD_PASSAGE_FORMAT,
        "rejected_paths": targets, "rejection_codes": {path: ["REWRITE_UNCHANGED"] for path in targets},
    }
    context = rewrite.rewrite_prompt_context(HELD_EDIT_PROFILE, {"source_bound_rewrite": marker}, None)
    raw = {"rewrites": [{"slot": n, "candidates": [label] * 3} for n, label in enumerate(labels, 1)]}
    return source, raw, context


def test_recover_only_the_three_exact_model_labels_after_replaying_the_saved_failure():
    source, raw, context = _model_legend_edit()
    before = deepcopy((source, raw, context))
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=HELD_EDIT_PROFILE)
    saved_hash = "4a09f941f83d91ccd720ebb50a3a63463e8618d19a37fc8243274716906048bf"
    assert sha256(prompt.encode()).hexdigest() == saved_hash
    version = auto._auto_prompt_version(
        source, context=context, profile_version=HELD_EDIT_PROFILE, prompt_hash=saved_hash,
    )
    assert version == "full-prose-auto-prompt-v55"
    with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
        rewrite.resolve_rewrite_response(source, raw, HELD_EDIT_PROFILE, context)
    reply, paths = _recover_model_legend(source, raw, context)
    assert paths == ["/blocks/1/text", "/blocks/6/text", "/blocks/11/text"]
    assert _recover_model_legend(source, raw, context) == (reply, paths)
    assert (source, raw, context) == before
    for original, row in zip(context["patch"]["draft"]["replacements"], reply["replacements"], strict=True):
        if row["path"] in paths:
            assert row["action"] == "retain" and row["text"] == original["text"]
        else:
            assert row == original
    with pytest.raises(ValueError, match="^REWRITE_UNCHANGED$"):
        auto.render_auto(source, reply, profile_version=HELD_EDIT_PROFILE, prompt_version=version)

    options = {"profile_version": HELD_EDIT_PROFILE, "prompt_version": auto.MODEL_LEGEND_GUARD}
    candidate = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, candidate, response=reply, **options)
    assert validation.passed and validation.report["retained_paths"] == paths
    score = _check_recovered_document(source, candidate, validation, auto.MODEL_LEGEND_GUARD, uuid4())
    assert (score["new_phrases"], score["phrases"]) == (36, 39)
    swapped = deepcopy(candidate)
    swapped["blocks"][2]["text"] = "8 - E-Series."
    with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
        auto.require_current_publication_checks(source, swapped, saved_prompt_version=auto.MODEL_LEGEND_GUARD)
    reply["replacements"][1]["text"] = "Install the pump cover."
    with pytest.raises(ValueError, match="^REWRITE_ACTION_MUTATION$"):
        auto.render_auto(source, reply, **options)


@pytest.mark.parametrize("index,change", [
    (0, {"status": "unavailable"}), (1, {"type": "step"}), (1, {"protected_text": True}),
    (1, {"text": "4 - F-Series."}), (1, {"text": "8 - E-Series."}), (1, {"text": "18 - F-Series."}),
    (1, {"text": "8 - Inspect."}), (1, {"text": "8 - F-Series. Remove the cover."}),
    (2, {"text": "7 - Bronco."}),
])
def test_model_legend_needs_distinct_numbered_model_names_and_an_illustration(index, change):
    source, _, _ = _model_legend_edit()
    source["blocks"][index].update(change)
    assert not auto.model_legend_paths(source)


def test_model_legend_repair_keeps_a_successful_edit_from_the_same_reply():
    source, raw, context = _model_legend_edit()
    patch = context["patch"]
    row = patch["draft"]["replacements"][1]
    row["text"] = _SOURCE
    patch["targets"].insert(1, row["path"])
    context["rejection_codes"][row["path"]] = ["REWRITE_UNCHANGED"]
    raw["rewrites"].insert(1, {"candidates": [_REPLACEMENT] * 3})
    for slot, rewrite_row in enumerate(raw["rewrites"], 1):
        rewrite_row["slot"] = slot
    reply, paths = _recover_model_legend(source, raw, context)
    assert row["path"] not in paths
    assert reply["replacements"][1] == {**row, "text": _REPLACEMENT}

    # If any legend entry was already selected, the failed group is incomplete.
    raw["rewrites"][0]["candidates"] = ["8 - E-Series."] * 3
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        _recover_model_legend(source, raw, context)


def test_recovery_rejects_missing_prior_failure_and_unrelated_placeholders():
    source, raw, context = _model_legend_edit()
    incomplete = {**context, "rejection_codes": {}}
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        _recover_model_legend(source, raw, incomplete)
    context["patch"]["draft"]["replacements"][1]["text"] = _SOURCE
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        _recover_model_legend(source, raw, context)


def test_model_labels_still_count_against_the_workshop_wording_threshold():
    source, raw, context = _model_legend_edit(short=True)
    reply, _ = _recover_model_legend(source, raw, context)
    options = {"profile_version": HELD_EDIT_PROFILE, "prompt_version": auto.MODEL_LEGEND_GUARD}
    candidate = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, candidate, response=reply, **options)
    assert validation.passed
    with pytest.raises(QualityHold, match=WORDING_LOW):
        _check_recovered_document(source, candidate, validation, auto.MODEL_LEGEND_GUARD, uuid4())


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


_SECTION = "82 - Brakes, ABS/Hydraulic/Mechanical"
_UNIT = "Integrated Control Unit (ICU)"
_PROCEDURE = f"{_SECTION}/{_UNIT}/Removal and Installation"
_REPLACE = f"Replace the ABS control unit. (Refer to {_PROCEDURE})."
_RECAST = (
    "Replace the control unit for the ABS. For removal and installation, see "
    "the ICU (integrated control unit) procedure under Hydraulic/Mechanical in section 82 (Brakes, ABS)."
)


def _diagnostic_question():
    source = document("Is the signal active?", "Yes", _REPLACE, "No", "End the test.")
    for index in (2, 4):
        block = source["blocks"][index]
        block.update(type="unordered_list", items=[block.pop("text")])
    return source


@pytest.mark.parametrize("profile", (auto.PROFILE, auto.SOURCE_BOUND_REWRITE_PROFILE))
def test_fresh_diagnostic_prompt_binds_the_action_and_answers_but_replays_older_prompts(profile):
    source = _diagnostic_question()
    options = {"context": {}, "profile_version": profile}
    base = auto._base_auto_prompt(source, include_unique_tokens=True, **options)
    prior = auto._workshop_prompt(base, component_actions=True, phrase_guidance=True)
    prompt = auto.build_auto_prompt(source, include_unique_tokens=True, **options)
    assert prompt != prior
    assert [s.get("required_text") for s in json.loads(prompt)["slots"]] == [
        None, "If so", _RECAST, "Otherwise", None,
    ]
    for saved in (prior, prompt):
        assert auto._auto_prompt_version(
            source, prompt_hash=sha256(saved.encode()).hexdigest(), **options,
        ) == json.loads(saved)["prompt_version"]


@pytest.mark.parametrize("original", [
    _REPLACE.replace("Replace", "Inspect"), _REPLACE.replace("Replace", "Do not replace"),
    _REPLACE.replace("ABS", "HVAC", 1), _REPLACE.replace("ABS/", "ESC/"),
    _REPLACE.replace("ICU", "ECU"), _REPLACE.replace("82", ""),
    _REPLACE.replace("Mechanical", "Electrical"), _REPLACE.replace(" and Installation", ""),
    "If needed, " + _REPLACE, _REPLACE + " Then test the unit.",
])
def test_recast_requires_the_complete_unconditional_replacement_and_its_own_referral(original):
    assert recast_unit_referral(original) is None


def test_answer_labels_need_both_choices_and_their_own_lists():
    for index, change in [
        (0, {"text": "Signal test"}), (1, {"text": "No"}), (2, {"items": []}),
        (3, {"protected_text": True}), (4, {"type": "ordered_list"}),
    ]:
        source = _diagnostic_question()
        source["blocks"][index].update(change)
        assert diagnostic_answer_labels(source) == {}


def test_saved_diagnostic_repair_preserves_branches_and_the_operation_beyond_the_referral():
    source = _diagnostic_question()
    partial = f"For ABS control unit removal and installation, see {_SECTION}/{_UNIT}."
    draft = response("Is this signal active?", "Correct", partial, "Incorrect", "Testing is finished.",
                     introduction="This procedure covers a signal test.")
    rows = draft["replacements"]
    for index in (2, 4):
        rows[index]["path"] = f"/blocks/{index}/items/0"
    path = rows[2]["path"]
    context = {"publication_scope": True, "pooled": True, "patch": {"draft": draft, "targets": [path]}}
    saved = {"rewrites": [{"slot": 1, "candidates": [partial] * 3}]}
    reply, changes = _recast_held_steps(source, saved, context)
    assert changes == ["/blocks/1/text", path, "/blocks/3/text"]
    assert [r["text"] for r in reply["replacements"]] == [
        rows[0]["text"], "If so", _RECAST, "Otherwise", rows[4]["text"],
    ]
    assert rows[2]["text"] == saved["rewrites"][0]["candidates"][0] == partial
    version = json.loads(auto.build_auto_prompt(source, context={}))["prompt_version"]
    candidate = auto.render_auto(source, reply, prompt_version=version)
    require_authored_procedure_scope(source, candidate, rewritten_paths=changes)
    body = {"blocks": candidate["blocks"][1:]}
    for target, wording in [
        (changes[0], "Otherwise"), (changes[2], "If so"), (path, partial),
        (path, _RECAST.replace("82", "83")), (path, _RECAST.replace("Replace", "Check")),
    ]:
        previous = auto.full._get(body, target)
        auto.full._set(body, target, wording)
        with pytest.raises(ValueError, match="^REWRITE_CLAUSE_MUTATION$"):
            require_authored_procedure_scope(source, candidate, rewritten_paths=changes)
        auto.full._set(body, target, previous)
