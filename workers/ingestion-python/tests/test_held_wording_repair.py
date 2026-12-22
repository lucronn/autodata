"""Replay scoped edits against completed held selections and rejected feedback."""

from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, held_rewrite, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    HELD_EDIT_PROFILE, HELD_FEEDBACK_PROFILE, HELD_PASSAGE_FORMAT, HELD_PATCH_PROFILE,
)
from autodata_ingestion.retained_held_patch import (
    CHECKPOINT, _check_recovered_document, _repair_held_wording, recover_held_patch, resolve_held_patch_recovery,
)
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from lifecycle_support import fresh_database, runtime
from test_held_rewrite import (
    Draft, _ACCEPTED, _EXTRA_SOURCE, _PUBLISHED, _REAR, _REPLACEMENT, _SOURCE, _TORQUE, _TORQUE_ACTION, _WRONG_SIDE,
    _held_v5, _proposals, _rejected_patch, failed_mixed_edit,
)
from test_procedure_rewrite_full import document
from test_published_rewrite import _saved_publication
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import source_job
from test_source_revision_reprojection import all_rows


_COVER = "/blocks/0/text"
_FILTER = "/blocks/3/text"
_INSTALL = "Install the filter on the pump."
_FIT = "Fit the pump filter."
_SELECTED = "Remove the cover on the pump."


def _edit(source, selected, text):
    return {
        "source_sha256": sha256(source.encode()).hexdigest(),
        "prior_sha256": sha256(selected.encode()).hexdigest(),
        "text": text,
    }


@pytest.mark.parametrize("profile,prompt_hash", [
    (HELD_PATCH_PROFILE, "c8826ac0cab1cb7e9914d906b07bce2e3cd3e6feed7acfc016f31da39a7b7dec"),
    (HELD_EDIT_PROFILE, "edcf1eff13fedf237f91711ca8d79570ec6b068627a1e754f21e12879654f369"),
])
def test_earlier_wording_hold_binds_the_selected_text_and_saved_prompt(profile, prompt_hash):
    source = document(_SOURCE, _TORQUE_ACTION, _EXTRA_SOURCE)
    patch = held_draft.patch_plan(source, {
        "introduction": "This procedure describes pump cover removal.", **_proposals(_PUBLISHED, _ACCEPTED),
    })
    marker = {"patch": patch}
    if profile == HELD_EDIT_PROFILE:
        marker["draft_format"] = HELD_PASSAGE_FORMAT
    checkpoint = {"normalized_document": source, "source_bound_rewrite": marker}
    prior = {"rewrite_profile_version": profile, "checkpoint": checkpoint, "error_code": WORDING_LOW}
    attempt = {"response": _proposals(_SELECTED), "prompt_hash": prompt_hash}
    context = rewrite.rewrite_prompt_context(profile, checkpoint, None)
    version = auto._auto_prompt_version(source, context=context, profile_version=profile, prompt_hash=prompt_hash)
    assert version == "full-prose-auto-prompt-v55"
    args = None, prior, None, attempt, context
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        _repair_held_wording(*args, {_COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)})
    reply, paths = _repair_held_wording(*args, {_COVER: _edit(_SOURCE, _SELECTED, _REPLACEMENT)})
    assert paths == [_COVER]
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _TORQUE_ACTION, _ACCEPTED]
    options = {"prompt_version": version, "profile_version": profile}
    candidate = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, candidate, response=reply, **options)
    assert validation.passed
    _check_recovered_document(source, candidate, validation, version, uuid4())


@pytest.fixture
def rejected_feedback(failed_mixed_edit):
    cur, prior, candidate, attempt = failed_mixed_edit
    patch = held_rewrite._rejected_patch_binding(cur, prior, candidate, attempt)["patch"]
    checkpoint = prior["checkpoint"]
    checkpoint["source_bound_rewrite"] = {"draft_format": HELD_PASSAGE_FORMAT, "patch": held_draft.bind_selection(patch)}
    prior["rewrite_profile_version"] = HELD_FEEDBACK_PROFILE
    context = rewrite.rewrite_prompt_context(HELD_FEEDBACK_PROFILE, checkpoint, None)
    prompt = rewrite.build_rewrite_prompt(
        checkpoint["normalized_document"], context=context, profile_version=HELD_FEEDBACK_PROFILE,
    )
    attempt["prompt_hash"] = sha256(prompt.encode()).hexdigest()
    attempt["response"] = _proposals(_PUBLISHED, "Take the cap off.", "Remove the filter from the pump.")
    edits = {_FILTER: _edit(_INSTALL, _INSTALL, _FIT), _COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)}
    return cur, prior, candidate, attempt, context, edits


def test_feedback_repair_replays_partial_success_and_checks_final_wording(rejected_feedback):
    cur, prior, candidate, attempt, context, edits = rejected_feedback
    source = prior["checkpoint"]["normalized_document"]
    before = deepcopy((prior, candidate, attempt, edits))
    version = auto._auto_prompt_version(
        source, context=context, profile_version=HELD_FEEDBACK_PROFILE, prompt_hash=attempt["prompt_hash"],
    )
    options = {"prompt_version": version, "profile_version": HELD_FEEDBACK_PROFILE}

    def check(changes):
        reply, paths = _repair_held_wording(cur, prior, candidate, attempt, context, changes)
        document = auto.render_auto(source, reply, **options)
        validation = auto.validate_auto(source, document, response=reply, **options)
        assert validation.passed
        _check_recovered_document(source, document, validation, version, uuid4())
        return paths, [row["text"] for row in reply["replacements"]]

    with pytest.raises(QualityHold, match=WORDING_LOW):
        check({_FILTER: edits[_FILTER]})
    assert check(edits) == ([_COVER, _FILTER], [_REPLACEMENT, _ACCEPTED, "Take the cap off.", _FIT, _TORQUE_ACTION])
    assert (prior, candidate, attempt, edits) == before


def test_wording_hold_permits_only_overlapping_selected_rows(rejected_feedback):
    cur, prior, candidate, attempt, context, edits = rejected_feedback
    prior["error_code"] = WORDING_LOW
    attempt["response"] = _proposals(_PUBLISHED, "Take the cap off.", _FIT)
    args = cur, prior, candidate, attempt, context
    reply, paths = _repair_held_wording(*args, {_COVER: edits[_COVER]})
    assert paths == [_COVER]
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _ACCEPTED, "Take the cap off.", _FIT, _TORQUE_ACTION]
    edits[_FILTER] = _edit(_INSTALL, _FIT, "Fit the filter to the pump.")
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        _repair_held_wording(*args, edits)


@pytest.mark.parametrize("change", [
    "source_sha256", "prior_sha256", "extra_field", "source_copy", "unchanged", "unknown", "retained",
    "missing_placeholder", "missing_feedback", "unneeded", "nonoverlap", "action", "prompt",
])
def test_feedback_repair_rejects_unbound_or_unsafe_edits(rejected_feedback, change):
    cur, prior, candidate, attempt, context, edits = rejected_feedback
    error = "HELD_PATCH_RECOVERY_INVALID"
    if change in ("source_sha256", "prior_sha256", "extra_field"):
        edits[_COVER][change] = "0" * 64
    elif change == "source_copy":
        edits[_COVER]["text"] = _SOURCE
    elif change == "unchanged":
        edits[_COVER]["text"] = _PUBLISHED
    elif change == "unknown":
        edits["/introduction"] = edits[_COVER]
    elif change == "retained":
        edits["/blocks/4/text"] = _edit(_TORQUE_ACTION, _TORQUE_ACTION, "Tighten the bolts.")
    elif change == "missing_placeholder":
        del edits[_FILTER]
    elif change == "missing_feedback":
        context["feedback"] = {}
    elif change == "unneeded":
        attempt["response"]["rewrites"][0]["candidates"] = [_REPLACEMENT] * 3
        edits[_COVER] = _edit(_SOURCE, _REPLACEMENT, "Take the cover off the pump.")
    elif change == "nonoverlap":
        edits["/blocks/2/text"] = _edit("Remove the cap.", "Take the cap off.", "Take off the cap.")
    elif change == "action":
        edits[_FILTER]["text"] = "Remove the filter from the pump."
        error = "REWRITE_ACTION_MUTATION"
    else:
        attempt["prompt_hash"] = "0" * 64
        error = "HELD_REWRITE_EVIDENCE_INVALID"
    with pytest.raises(ValueError, match=f"^{error}$"):
        _repair_held_wording(cur, prior, candidate, attempt, context, edits)


def _earlier_hold(runtime, profile):
    args = _held_v5(runtime)
    patch = held_rewrite.schedule_held_rewrite(runtime.repo, runtime.article_id, **args, apply=True)
    if profile == HELD_PATCH_PROFILE:
        # Reproduce the historical unscoped patch before the worker builds its prompt.
        with runtime.repo.connect() as conn:
            conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint #- '{source_bound_rewrite,draft_format}'
                            WHERE source_fetch_job_id=%s AND status='pending'""", (patch.job_id,))
        job = patch
    else:
        assert run_job(runtime, patch.job_id, Draft(_PUBLISHED))
        args["expected_job_id"] = patch.job_id
        # A scoped v6 hold is eligible for the normal v9 edit only.
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            recover_held_patch(runtime.repo, runtime.article_id, **args,
                               wording_edits={_COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)})
        job = held_rewrite.schedule_held_rewrite(runtime.repo, runtime.article_id, **args, edit=True, apply=True)
    assert run_job(runtime, job.job_id, Draft(_SELECTED))
    prior = source_job(runtime, job.job_id)
    assert prior["rewrite_profile_version"] == profile
    assert (prior["status"], prior["phase"], prior["error_code"]) == ("needs_review", "publishing", WORDING_LOW)
    return {**args, "expected_job_id": job.job_id, "wording_edits": {_COVER: _edit(_SOURCE, _SELECTED, _REPLACEMENT)}}


@pytest.mark.parametrize("profile", [HELD_PATCH_PROFILE, HELD_EDIT_PROFILE])
def test_earlier_repair_preview_publish_and_evidence_replay_without_dispatch(runtime, profile):
    args = _earlier_hold(runtime, profile)
    _check_repair_publication(runtime, args, [_REPLACEMENT, _TORQUE, _ACCEPTED])


@pytest.mark.parametrize("profile", [HELD_PATCH_PROFILE, HELD_EDIT_PROFILE])
def test_earlier_repair_rechecks_the_attempt_and_ancestry_on_apply(runtime, profile):
    args = _earlier_hold(runtime, profile)
    preview = recover_held_patch(runtime.repo, runtime.article_id, **args)
    args.update(apply=True, expected_repaired_hash=preview["repaired_document_hash"])
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_STALE$"):
        recover_held_patch(runtime.repo, runtime.article_id, **{**args, "expected_source_revision_id": uuid4()})
    job_id = args["expected_job_id"]
    with runtime.repo.connect() as conn:
        if profile == HELD_PATCH_PROFILE:
            # A second successful delivery makes the selection ambiguous even with identical wording.
            changed = conn.execute("""INSERT INTO canonical_article_rewrite_attempts
                (rewrite_attempt_id, source_fetch_job_id, canonical_article_revision_id, lease_token, attempt_number,
                 provider, model, profile_version, prompt_hash, input_hash, status, response, response_hash,
                 dispatched_at, completed_at)
                SELECT gen_random_uuid(), source_fetch_job_id, canonical_article_revision_id, lease_token+1, attempt_number,
                       provider, model, profile_version, prompt_hash, input_hash, status, response, response_hash,
                       dispatched_at, completed_at FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s""",
                (job_id,))
        else:
            patch_id = source_job(runtime, job_id)["checkpoint"]["source_bound_rewrite"]["prior_job_id"]
            ancestor_id = source_job(runtime, patch_id)["checkpoint"]["source_bound_rewrite"]["prior_job_id"]
            changed = conn.execute("""UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('0',64)
                                      WHERE source_fetch_job_id=%s""", (ancestor_id,))
        assert changed.rowcount == 1
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        recover_held_patch(runtime.repo, runtime.article_id, **args)
    assert all_rows(runtime.repo) == before


@pytest.mark.parametrize("rejected", [False, True])
def test_feedback_repair_preview_publish_and_evidence_replay_without_dispatch(runtime, rejected):
    args = _rejected_patch(runtime, text=_PUBLISHED)
    edit = held_rewrite.schedule_held_rewrite(runtime.repo, runtime.article_id, **args, apply=True)
    first, second = _REAR
    assert run_job(runtime, edit.job_id, Draft(_PUBLISHED, rear={first: _REAR[first], second: _WRONG_SIDE[second]}))
    del args["edit"]
    args["expected_job_id"] = edit.job_id
    job = held_rewrite.schedule_held_rewrite(runtime.repo, runtime.article_id, **args, feedback=True, apply=True)
    assert run_job(runtime, job.job_id, Draft(_PUBLISHED, rear=_WRONG_SIDE if rejected else _REAR))
    assert source_job(runtime, job.job_id)["error_code"] == ("REWRITE_UNCHANGED" if rejected else WORDING_LOW)
    edits = {_COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)}
    if rejected:
        edits["/blocks/4/text"] = _edit(second, second, _REAR[second])
    args.update(expected_job_id=job.job_id, wording_edits=edits)
    _check_repair_publication(runtime, args, [_REPLACEMENT, _TORQUE, _ACCEPTED, *_REAR.values()])


def _check_repair_publication(runtime, args, expected):
    runtime.reset_counters()
    edits = args["wording_edits"]
    before = all_rows(runtime.repo)
    preview = recover_held_patch(runtime.repo, runtime.article_id, **args)
    assert preview["paths"] == list(edits) and preview["new_model_dispatches"] == 0
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        recover_held_patch(runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash="0" * 64)
    assert all_rows(runtime.repo) == before

    result = recover_held_patch(
        runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash=preview["repaired_document_hash"],
    )
    current = runtime.read_current()
    assert result == {**preview, "revision_id": str(current["canonical_revision_id"])}
    assert current["content_origin"] == "canonical"
    published = source_job(runtime, current["job_id"])
    audit = published["checkpoint"][CHECKPOINT]
    assert audit["evidence"]["wording_edits"] == edits
    revision, saved, reply = _saved_publication(runtime, current["source_revision_id"])
    assert revision["canonical_document"] == current["document"]
    assert [row["text"] for row in reply["replacements"]] == expected
    assert saved == attempt_rows(runtime, args["expected_job_id"])[0]
    assert all_rows(runtime.repo)["canonical_article_rewrite_attempts"] == before["canonical_article_rewrite_attempts"]
    assert all(runtime.counters()[key] == 0 for key in ("source", "asset", "model"))

    # Alter both audit copies so their equality alone cannot prove the edit.
    audit["evidence"]["wording_edits"][_COVER]["prior_sha256"] = "0" * 64
    revision["model_metadata"][CHECKPOINT] = audit
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                              (runtime.article_id,)).fetchone()
        with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            resolve_held_patch_recovery(cur, published, article, revision)
