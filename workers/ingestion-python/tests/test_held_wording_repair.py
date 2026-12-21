"""Replay scoped edits against a completed or rejected held feedback round."""

from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, held_rewrite, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import HELD_FEEDBACK_PROFILE, HELD_PASSAGE_FORMAT
from autodata_ingestion.retained_held_patch import (
    CHECKPOINT, _check_recovered_document, _repair_held_wording, recover_held_patch, resolve_held_patch_recovery,
)
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from lifecycle_support import fresh_database, runtime
from test_held_rewrite import (
    Draft, _ACCEPTED, _PUBLISHED, _REAR, _REPLACEMENT, _SOURCE, _TORQUE, _WRONG_SIDE, _proposals,
    _rejected_patch, failed_mixed_edit,
)
from test_published_rewrite import _saved_publication
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import source_job
from test_source_revision_reprojection import all_rows


_COVER = "/blocks/0/text"
_FILTER = "/blocks/3/text"
_INSTALL = "Install the filter on the pump."
_FIT = "Fit the pump filter."


def _edit(source, selected, text):
    return {
        "source_sha256": sha256(source.encode()).hexdigest(),
        "prior_sha256": sha256(selected.encode()).hexdigest(),
        "text": text,
    }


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
    assert check(edits) == ([_COVER, _FILTER], [_REPLACEMENT, _ACCEPTED, "Take the cap off.", _FIT, _TORQUE])
    assert (prior, candidate, attempt, edits) == before


def test_wording_hold_permits_only_overlapping_selected_rows(rejected_feedback):
    cur, prior, candidate, attempt, context, edits = rejected_feedback
    prior["error_code"] = WORDING_LOW
    attempt["response"] = _proposals(_PUBLISHED, "Take the cap off.", _FIT)
    args = cur, prior, candidate, attempt, context
    reply, paths = _repair_held_wording(*args, {_COVER: edits[_COVER]})
    assert paths == [_COVER]
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _ACCEPTED, "Take the cap off.", _FIT, _TORQUE]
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
        edits["/blocks/4/text"] = _edit(_TORQUE, _TORQUE, "Tighten the bolts.")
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
    runtime.reset_counters()
    edits = {_COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)}
    if rejected:
        edits["/blocks/4/text"] = _edit(second, second, _REAR[second])
    args.update(expected_job_id=job.job_id, wording_edits=edits)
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
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _TORQUE, _ACCEPTED, *_REAR.values()]
    assert saved == attempt_rows(runtime, job.job_id)[0]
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
