"""A held Terra edit can replace one exact pump instruction while preserving the reader."""

from copy import deepcopy
from uuid import uuid4

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    PUBLISHED_CORRECTION_PROFILE, PUBLISHED_EDIT_PROFILE, PUBLISHED_REWRITE_PROFILE,
)
from autodata_ingestion.retained_component_recast import CHECKPOINT, _recast, recover_component_recast
from autodata_ingestion.workshop_quality import WORDING_LOW, require_workshop_revision
from lifecycle_support import fresh_database, runtime
from test_phrase_edit import _reply
from test_procedure_rewrite_full import document, response
from test_published_rewrite import (
    _ACCEPTED, _INSPECTION, _PUBLISHED, _SOURCE, _saved_publication, _schedule, _seed_publication, _served, _terra,
)
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import WorkerStopped, source_job
from test_source_revision_reprojection import all_rows


_PUMP = "Remove the bolts and the oil pump screen and pickup tube."
_PREVIOUS = "Take out the bolts. Remove the oil pump’s screen and its pickup tube."
_NEW = "Take out the bolts. Remove both oil pump parts: the screen and the pickup tube."
_EDIT = "Remove the cover on the pump."


def test_recast_only_accepts_the_prescribed_row_and_proves_every_other_block():
    source = document(_SOURCE, _PUMP, _INSPECTION)
    saved = response(_EDIT, _PREVIOUS, _ACCEPTED, introduction="This procedure describes pump cover removal.")
    candidate = auto.render_auto(source, saved, prompt_version=auto._COMPONENT_ACTION_PROMPT_VERSION,
                                 profile_version=PUBLISHED_EDIT_PROFILE)
    updated, validation, reply, paths, previous, version = _recast(source, candidate, saved)
    assert (previous, version) == ("full-prose-auto-prompt-v72", "full-prose-auto-prompt-v76")
    assert validation.passed and paths == ["/blocks/1/text"]
    assert [row["text"] for row in reply["replacements"]] == [_EDIT, _NEW, _ACCEPTED]
    assert saved["replacements"][1]["text"] == _PREVIOUS
    assert require_workshop_revision(source, updated, uuid4())["new_phrases"] == 15
    for index in (0, 1, 2, 3):
        changed = deepcopy(candidate)
        changed["blocks"][index]["text"] += " Extra text."
        with pytest.raises(ValueError, match="COMPONENT_RECAST_INVALID"):
            _recast(source, changed, saved)
    for text in (_NEW, _PREVIOUS.replace("pickup", "feed"), auto.recast_short_procedure(_PUMP)):
        altered = deepcopy(saved)
        altered["replacements"][1]["text"] = text
        with pytest.raises(ValueError, match="COMPONENT_RECAST_INVALID"):
            _recast(source, candidate, altered)


@pytest.fixture
def held_component_edit(runtime, monkeypatch):
    # Seed real v72 prompt hashes and all three saved Terra deliveries.
    apply_actions = auto._apply_component_actions
    with monkeypatch.context() as legacy:
        legacy.setattr(auto, "_apply_component_actions",
                       lambda plan, *, draft=None, **kw: apply_actions(plan, draft=draft, pump_actions=False))
        # The v72 request predates the per-passage phrase list. Build the
        # original bytes here so replay has to verify the actual legacy hash.
        workshop_prompt = auto._workshop_prompt

        def original_prompt(prompt, *, phrase_guidance=False, **options):
            return workshop_prompt(prompt, phrase_guidance=False, **options)

        legacy.setattr(auto, "_workshop_prompt", original_prompt)
        args = _seed_publication(runtime, legacy, extra={_PUMP: _PREVIOUS, _INSPECTION: _ACCEPTED})
        for profile in (PUBLISHED_REWRITE_PROFILE, PUBLISHED_CORRECTION_PROFILE, PUBLISHED_EDIT_PROFILE):
            job_id = _schedule(runtime, {
                **args, "correct": profile == PUBLISHED_CORRECTION_PROFILE, "edit": profile == PUBLISHED_EDIT_PROFILE,
            }).job_id
            text = _EDIT if profile == PUBLISHED_EDIT_PROFILE else _PUBLISHED
            model = _terra(runtime, profile=profile, respond=lambda prompt: _reply(text))
            assert run_job(runtime, job_id, model)
            job = source_job(runtime, job_id)
            assert job["status"] == "needs_review" and job["error_code"] == WORDING_LOW, runtime.diagnostics()
            args["expected_job_id"] = job_id
    runtime.reset_counters()
    return args


def test_recast_publishes_the_exact_preview_and_replays_the_saved_delivery(runtime, held_component_edit):
    args = held_component_edit
    original = _served(runtime)
    before = all_rows(runtime.repo)
    preview = recover_component_recast(runtime.repo, runtime.article_id, **args)
    assert preview["paths"] == ["/blocks/3/text"] and preview["revision_id"] is None
    assert preview["quality"]["new_phrases"] == 15 and preview["quality"]["phrases"] == 16
    assert preview["new_model_dispatches"] == 0 and all_rows(runtime.repo) == before
    for key in ("expected_job_id", "expected_source_revision_id", "expected_published_revision_id"):
        with pytest.raises(ValueError, match="COMPONENT_RECAST_STALE"):
            recover_component_recast(runtime.repo, runtime.article_id, **{**args, key: uuid4()})
    for wrong in (None, "0" * 64):
        with pytest.raises(ValueError, match="COMPONENT_RECAST_INVALID"):
            recover_component_recast(runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash=wrong)

    def interrupt(stage):
        assert stage == "inside_publication" and _served(runtime) == original
        raise WorkerStopped

    args.update(apply=True, expected_repaired_hash=preview["repaired_document_hash"])
    with pytest.raises(WorkerStopped):
        recover_component_recast(runtime.repo, runtime.article_id, **args, hooks=interrupt)
    assert all_rows(runtime.repo) == before
    result = recover_component_recast(runtime.repo, runtime.article_id, **args)
    current = _served(runtime)
    assert result == {**preview, "revision_id": str(current["canonical_revision_id"])}
    assert current["images"] == original["images"] and current["source_revision_id"] == original["source_revision_id"]
    assert _EDIT in current["body"] and _NEW in current["body"] and _PREVIOUS not in current["body"]
    assert not current["quality"]["below_minimum"]
    revision, attempt, reply = _saved_publication(runtime, current["source_revision_id"])
    assert revision["canonical_document"] == current["document"] and reply["replacements"][2]["text"] == _NEW
    assert [attempt] == attempt_rows(runtime, args["expected_job_id"])
    proof = revision["model_metadata"][CHECKPOINT]["evidence"]
    assert proof["prior_job_id"] == str(args["expected_job_id"]) and proof["new_model_dispatches"] == 0
    assert proof["published_revision_id"] == str(original["canonical_revision_id"])
    after = all_rows(runtime.repo)
    for table in ("canonical_article_source_revisions", "canonical_article_source_observations",
                  "canonical_article_rewrite_attempts", "source_snapshots", "source_artifacts"):
        assert after[table] == before[table]
    for table in ("canonical_article_revisions", "publication_events", "source_fetch_jobs"):
        assert len(after[table]) == len(before[table]) + 1 and all(row in after[table] for row in before[table])
    assert all(runtime.counters()[key] == 0 for key in ("source", "asset", "model"))
    with pytest.raises(ValueError, match="COMPONENT_RECAST_STALE"):
        recover_component_recast(runtime.repo, runtime.article_id, **args)
    with runtime.repo.connect() as conn:
        conn.execute("""UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('0',64)
                        WHERE canonical_article_revision_id=%s""", (original["canonical_revision_id"],))
    with pytest.raises(ValueError):
        _saved_publication(runtime, current["source_revision_id"])


@pytest.mark.parametrize("tamper", ["candidate", "attempt", "ancestor"])
def test_recast_rechecks_the_held_draft_and_ancestry_on_apply(runtime, held_component_edit, tamper):
    args = held_component_edit
    original = _served(runtime)
    preview = recover_component_recast(runtime.repo, runtime.article_id, **args)
    job = source_job(runtime, args["expected_job_id"])
    with runtime.repo.connect() as conn:
        if tamper == "candidate":
            conn.execute("""UPDATE canonical_article_revisions SET canonical_body='different'
                            WHERE transformation_key=%s""", (job["transformation_key"],))
        elif tamper == "attempt":
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('0',64)
                            WHERE source_fetch_job_id=%s""", (args["expected_job_id"],))
        else:
            conn.execute("""UPDATE source_fetch_jobs SET checkpoint=jsonb_set(checkpoint,
                '{source_bound_rewrite,correction_evidence_hash}',to_jsonb(repeat('0',64)))
                WHERE source_fetch_job_id=%s""", (job["checkpoint"]["source_bound_rewrite"]["correction_job_id"],))
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError):
        recover_component_recast(runtime.repo, runtime.article_id, **args, apply=True,
                                 expected_repaired_hash=preview["repaired_document_hash"])
    assert all_rows(runtime.repo) == before and _served(runtime) == original
