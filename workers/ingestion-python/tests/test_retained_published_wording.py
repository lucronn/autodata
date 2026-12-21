"""Replay verified published correction and feedback holds, keeping the reader and retained links intact."""

from hashlib import sha256
from unittest.mock import Mock
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, procedure_rewrite_auto as auto, workshop_quality
from autodata_ingestion import retained_component_recast as recast, retained_published_wording as wording
from autodata_ingestion.article_document import project_ordered_document
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, NORMALIZATION_VERSION, PUBLISHED_CORRECTION_PROFILE,
    PUBLISHED_EDIT_PROFILE, PUBLISHED_FEEDBACK_PROFILE, PUBLISHED_REWRITE_PROFILE,
    RETAINED_SERVICE_WORDING_FOLLOW_UP_PROFILE, SOURCE_BOUND_CORRECTION_PROFILE, digest_json,
)
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.retained_held_patch import _apply_wording_edits, _check_recovered_document
from autodata_ingestion.retained_published_wording import (
    CHECKPOINT, recover_published_wording, resolve_published_wording,
)
from autodata_ingestion.source_article_capture import _walk
from autodata_ingestion.source_job_persistence import ensure_article_job
from lifecycle_support import fresh_database, runtime
from test_first_draft_recovery_worker import scope_fixture_article
from test_held_wording_repair import _edit
from test_phrase_edit import _reply
from test_procedure_rewrite_full import document, response
from test_published_rewrite import (
    HistoricalDraft, _PUBLISHED, _REPLACEMENT, _SOURCE, _TORQUE, _reply as _full_reply,
    _saved_publication, _schedule, _served, _terra,
)
from test_source_bound_correction_worker import attempt_rows
from test_source_bound_rewrite_worker import run_job
from test_source_bound_sentence_worker import WorkerStopped, source_job
from test_source_revision_reprojection import all_rows


_COVER = "/blocks/0/text"
_SELECTED = "The cover must be removed from the pump."


@pytest.mark.parametrize("labels,phrases", [({}, 3), ({_COVER: ["cover"]}, 2)])
def test_published_edits_bind_the_selected_text_and_exclude_link_labels_from_scoring(labels, phrases):
    source = document(_SOURCE)
    selected = response(_SELECTED, introduction="This procedure describes pump cover removal.")
    version = held_draft._plan(source, labels, draft=selected)["prompt_version"]
    options = {"prompt_version": version, "profile_version": PUBLISHED_FEEDBACK_PROFILE}

    def edit(prior, replacement):
        return _apply_wording_edits(
            source, selected, {_COVER: _edit(_SOURCE, prior, replacement)},
            retained_labels=labels, invalid="PUBLISHED_WORDING_INVALID",
        )

    with pytest.raises(ValueError, match="^PUBLISHED_WORDING_INVALID$"):
        edit(_PUBLISHED, _REPLACEMENT)
    if labels:
        with pytest.raises(ValueError, match="^REWRITE_INLINE_ARTICLE_LINK_MUTATION$"):
            edit(_SELECTED, "Take the pump Cover off.")
    reply, paths = edit(_SELECTED, _REPLACEMENT)
    assert paths == [_COVER] and selected["replacements"][0]["text"] == _SELECTED
    candidate = auto.render_auto(source, reply, **options)
    validation = auto.validate_auto(source, candidate, response=reply, **options)
    assert validation.passed
    quality = _check_recovered_document(source, candidate, validation, version, uuid4(), retained_labels=labels)
    assert quality["new_phrases"] == quality["phrases"] == phrases


@pytest.mark.parametrize("published_profile,published_prompt", [
    (SOURCE_BOUND_CORRECTION_PROFILE, "full-prose-auto-prompt-v61"),
    (RETAINED_SERVICE_WORDING_FOLLOW_UP_PROFILE, "full-prose-auto-prompt-v67"),
])
def test_v7_replays_the_scoped_selection_and_its_own_guard(monkeypatch, published_profile, published_prompt):
    source = document(_SOURCE)
    original = response(_PUBLISHED, introduction="This procedure describes pump cover removal.")
    published = auto.render_auto(source, original, prompt_version=published_prompt,
                                 profile_version=SOURCE_BOUND_CORRECTION_PROFILE)
    publication = {
        "canonical_article_revision_id": uuid4(), "canonical_document": published,
        "rewrite_result_hash": digest_json(published),
        "normalized_source_document": source, "normalized_source_hash": digest_json(source),
        "link_labels": {}, "links": [], "inline": [],
    }
    marker = {
        "draft_format": "published-passages-v2", "link_labels": {}, "prior_rewrite_profile": published_profile,
        "publication_patch": {"draft": original, "targets": [_COVER]},
    }
    profile = PUBLISHED_CORRECTION_PROFILE
    metadata = {
        "profile_version": profile, "model": OPENAI_MODEL, "provider": "openai",
        "prompt_hash": "3abad89b0113d4218a1494cc89e3abf92e4550211fbccb474aefb504640eab9c",
    }
    revision = uuid4()
    attempt = {
        **metadata, "rewrite_attempt_id": uuid4(), "canonical_article_revision_id": revision,
        "attempt_number": 1, "lease_token": 1, "dispatched_at": 1, "completed_at": 2,
        "status": "succeeded", "error_code": None, "input_hash": digest_json(source),
        "response": _reply(_SELECTED), "response_hash": digest_json(_reply(_SELECTED)),
    }
    version = "full-prose-auto-prompt-v55"
    selected = response(_SELECTED, introduction=original["introduction"])
    options = {"profile_version": profile, "prompt_version": version}
    held = auto.render_auto(source, selected, **options)
    validation = auto.validate_auto(source, held, response=selected, **options)
    projection = project_ordered_document(held)
    binding = {
        "canonical_article_id": uuid4(), "source_revision_id": uuid4(), "transformation_key": "fixture",
        "rewrite_profile_version": profile, "normalization_version": NORMALIZATION_VERSION,
    }
    candidate = {
        **binding, "canonical_article_revision_id": revision, "canonical_document": held, "model_metadata": metadata,
        "normalized_source_document": source, "normalized_source_hash": digest_json(source),
        "status": "validated", "review_status": "UNREVIEWED", "published_at": None,
        "rewrite_result_hash": digest_json(held), "validation_hash": digest_json(validation.report),
        "validation_report": validation.report, **{f"canonical_{key}": value for key, value in projection.items()},
    }
    checkpoint = {
        "source_bound_rewrite": marker, "candidate_revision_id": str(revision), "normalized_document": source,
        "normalized_hash": digest_json(source), "validation_hash": candidate["validation_hash"],
        "workshop_quality": workshop_quality.assess_workshop_revision(source, held, revision),
    }
    prior = {
        **binding, "checkpoint": checkpoint, "source_fetch_job_id": uuid4(), "lease_token": 1,
        "status": "needs_review", "phase": "publishing", "error_code": workshop_quality.WORDING_LOW,
        "retryable": False, "retry_count": 1, "next_attempt_at": None, "lease_owner": None, "lease_expires_at": None,
    }
    article = {
        "canonical_article_id": binding["canonical_article_id"], "descriptor_source_snapshot_id": uuid4(),
        "current_source_revision_id": binding["source_revision_id"],
    }
    captured = {
        "source_observation_id": uuid4(), "source_fingerprint": "fixture", "projection_version": "source-projection-v1",
    }

    def verified_publication(*args, repair, **kwargs):
        assert repair.prior_profiles == (SOURCE_BOUND_CORRECTION_PROFILE, RETAINED_SERVICE_WORDING_FOLLOW_UP_PROFILE)
        return publication, {"delivery": published_profile}

    def verified_candidate(*args, require_current):
        assert require_current
        return validation

    monkeypatch.setattr(recast, "_source_evidence", lambda *args, **kwargs: captured)
    monkeypatch.setattr(recast, "_publication", verified_publication)
    monkeypatch.setattr(recast.store, "automatic_candidate_validation", verified_candidate)

    def rebuild(replay=False):
        cur = Mock()
        cur.execute.return_value.fetchone.side_effect = [candidate, None]
        cur.execute.return_value.fetchall.return_value = [attempt]
        return wording._rebuild(cur, article, prior, lock=False, replay=replay,
                                wording_edits={_COVER: _edit(_SOURCE, _SELECTED, _REPLACEMENT)})

    plan = rebuild()
    assert plan.validation.passed and plan.validation.report["profile_version"] == profile
    assert plan.reply["replacements"][0]["text"] == _REPLACEMENT
    assert plan.evidence["guard_version"] == version and plan.evidence["new_model_dispatches"] == 0
    assert plan.evidence["prior_checkpoint_hash"] == digest_json(checkpoint)
    assert plan.evidence["archived_attempt"] == {
        "attempt_id": str(attempt["rewrite_attempt_id"]), "prompt_hash": metadata["prompt_hash"],
        "response_hash": attempt["response_hash"],
    }
    assert plan.evidence == rebuild(replay=True).evidence
    for row, key, changed in (
        (prior, "rewrite_profile_version", PUBLISHED_EDIT_PROFILE), (prior, "status", "dead_letter"),
        (prior, "error_code", "REWRITE_UNCHANGED"), (marker, "draft_format", "published-passages-v3"),
        (marker, "draft_format", "published-passages-v1"), (marker, "draft_format", None),
        (attempt, "status", "failed"), (attempt, "response_hash", "0" * 64),
    ):
        with monkeypatch.context() as altered, pytest.raises(ValueError):
            altered.setitem(row, key, changed)
            rebuild(replay=True)


def _links(runtime):
    with runtime.repo.connect() as conn:
        return (
            conn.execute("SELECT * FROM canonical_article_link_bindings").fetchall(),
            conn.execute("SELECT * FROM canonical_article_inline_link_bindings").fetchall(),
        )


@pytest.fixture
def published_feedback(runtime, monkeypatch):
    scope_fixture_article(runtime)
    html = (f"<p>{_SOURCE}</p><ul><li><mtr-doc-link document-id='fixture-details'>Pump Service</mtr-doc-link>"
            f"</li></ul><p>{_TORQUE}</p>").encode()
    runtime.servers["bankone"].body(html, "text/html")
    first = ensure_article_job(
        runtime.repo, runtime.article_id, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    )
    with monkeypatch.context() as legacy:
        legacy.setattr(workshop_quality, "require_workshop_revision", workshop_quality.assess_workshop_revision)
        assert run_job(runtime, first.job_id, HistoricalDraft(), registry=runtime.registry)
    prior = _served(runtime)
    [link] = [node for node in _walk(prior["document"]) if node.get("type") == "link"]
    instruction = prior["document"]["blocks"][1]
    owner = (runtime.article_id, prior["source_revision_id"], prior["canonical_revision_id"], sha256(html).hexdigest())
    with runtime.repo.connect() as conn:
        conn.execute("""INSERT INTO canonical_article_link_bindings (
            canonical_article_id, source_revision_id, canonical_article_revision_id, body_sha256,
            block_id, label_sha256, authored_id_sha256, target_ref_sha256
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (
            *owner, link["block_id"], sha256(b"Pump Service").hexdigest(),
            sha256(b"fixture-details").hexdigest(), sha256(b"fixture-target").hexdigest(),
        ))
        conn.execute("""INSERT INTO canonical_article_inline_link_bindings (
            canonical_article_id, source_revision_id, canonical_article_revision_id, body_sha256,
            block_id, item_index, label, label_sha256, authored_id_sha256, target_ref_sha256
        ) VALUES (%s,%s,%s,%s,%s,-1,'cover',%s,%s,%s)""", (
            *owner, instruction["block_id"], sha256(b"cover").hexdigest(),
            sha256(b"fixture-cover").hexdigest(), sha256(b"fixture-cover-target").hexdigest(),
        ))

    args = {
        "expected_job_id": first.job_id, "expected_source_revision_id": prior["source_revision_id"],
        "expected_published_revision_id": prior["canonical_revision_id"],
        "actor": "fixture", "reason": "Clarify the retained pump cover instruction.",
    }
    for profile, mode in (
        (PUBLISHED_REWRITE_PROFILE, {}), (PUBLISHED_CORRECTION_PROFILE, {"correct": True}),
        (PUBLISHED_EDIT_PROFILE, {"edit": True}), (PUBLISHED_FEEDBACK_PROFILE, {"feedback": True}),
    ):
        job_id = _schedule(runtime, {**args, **mode}).job_id
        text = _SELECTED if profile == PUBLISHED_FEEDBACK_PROFILE else _PUBLISHED
        model = _terra(runtime, profile=profile, respond=lambda prompt, text=text: (
            _full_reply(prompt, text) if "slots" in prompt else _reply(text)
        ))
        assert run_job(runtime, job_id, model)
        assert source_job(runtime, job_id)["error_code"] == workshop_quality.WORDING_LOW, runtime.diagnostics()
        args["expected_job_id"] = job_id
    assert _served(runtime) == prior
    runtime.reset_counters()
    return {**args, "wording_edits": {_COVER: _edit(_SOURCE, _SELECTED, _REPLACEMENT)}}


def test_published_wording_replays_the_exact_preview_and_links_without_dispatch(runtime, published_feedback):
    args = published_feedback
    original = _served(runtime)
    before, links = all_rows(runtime.repo), _links(runtime)
    preview = recover_published_wording(runtime.repo, runtime.article_id, **args)
    assert preview["paths"] == [_COVER] and preview["revision_id"] is None and preview["new_model_dispatches"] == 0
    assert preview["quality"]["new_phrases"] == preview["quality"]["phrases"] == 2
    for key in ("expected_job_id", "expected_source_revision_id", "expected_published_revision_id"):
        with pytest.raises(ValueError, match="^PUBLISHED_WORDING_STALE$"):
            recover_published_wording(runtime.repo, runtime.article_id, **{**args, key: uuid4()})
    for wrong in (None, "0" * 64):
        with pytest.raises(ValueError, match="^PUBLISHED_WORDING_INVALID$"):
            recover_published_wording(runtime.repo, runtime.article_id, **args, apply=True, expected_repaired_hash=wrong)
    for edit in (_edit(_SOURCE, _PUBLISHED, _REPLACEMENT), _edit(_SOURCE, _SELECTED, "Take the pump Cover off.")):
        with pytest.raises(ValueError):
            recover_published_wording(runtime.repo, runtime.article_id, **{**args, "wording_edits": {_COVER: edit}})
    assert all_rows(runtime.repo) == before and _links(runtime) == links

    def interrupt(stage):
        assert stage == "inside_publication" and _served(runtime) == original
        raise WorkerStopped

    args.update(apply=True, expected_repaired_hash=preview["repaired_document_hash"])
    with pytest.raises(WorkerStopped):
        recover_published_wording(runtime.repo, runtime.article_id, **args, hooks=interrupt)
    assert all_rows(runtime.repo) == before and _links(runtime) == links

    result = recover_published_wording(runtime.repo, runtime.article_id, **args)
    current = _served(runtime)
    assert result == {**preview, "revision_id": str(current["canonical_revision_id"])}
    assert current["quality"]["new_phrases"] == current["quality"]["phrases"] == 2
    assert current["source_revision_id"] == original["source_revision_id"]
    for [old], rows in zip(links, _links(runtime), strict=True):
        assert len(rows) == 2 and old in rows
        [copied] = [row for row in rows if row != old]
        expected = {**old, "canonical_article_revision_id": current["canonical_revision_id"]}
        if "created_at" in old:
            expected["created_at"] = copied["created_at"]
        assert copied == expected

    revision, saved, reply = _saved_publication(runtime, current["source_revision_id"])
    assert revision["canonical_document"] == current["document"]
    assert [row["text"] for row in reply["replacements"]] == [_REPLACEMENT, _TORQUE]
    assert [saved] == attempt_rows(runtime, args["expected_job_id"])
    published = source_job(runtime, runtime.read_current()["job_id"])
    audit = published["checkpoint"][CHECKPOINT]
    assert audit == revision["model_metadata"][CHECKPOINT]
    assert audit["evidence"]["wording_edits"] == args["wording_edits"]
    after = all_rows(runtime.repo)
    assert after["canonical_article_rewrite_attempts"] == before["canonical_article_rewrite_attempts"]
    for table in ("canonical_article_revisions", "source_fetch_jobs", "publication_events"):
        assert len(after[table]) == len(before[table]) + 1 and all(row in after[table] for row in before[table])
    assert all(runtime.counters()[key] == 0 for key in ("source", "asset", "model"))
    with pytest.raises(ValueError, match="^PUBLISHED_WORDING_STALE$"):
        recover_published_wording(runtime.repo, runtime.article_id, **args)

    # Matching forged audit copies must still fail independent replay of the selected feedback draft.
    audit["evidence"]["wording_edits"][_COVER]["prior_sha256"] = "0" * 64
    revision["model_metadata"][CHECKPOINT] = audit
    with runtime.repo.connect() as conn, conn.cursor() as cur:
        article = cur.execute("SELECT * FROM canonical_articles WHERE canonical_article_id=%s",
                              (runtime.article_id,)).fetchone()
        with pytest.raises(ValueError, match="^PUBLISHED_WORDING_INVALID$"):
            resolve_published_wording(cur, published, article, revision)

    with runtime.repo.connect() as conn:
        conn.execute("""UPDATE canonical_article_link_bindings SET target_ref_sha256=repeat('0',64)
                        WHERE canonical_article_revision_id=%s""", (current["canonical_revision_id"],))
    with pytest.raises(ValueError, match="^PUBLISHED_WORDING_INVALID$"):
        _saved_publication(runtime, current["source_revision_id"])


@pytest.mark.parametrize("change", ["generation", "attempt", "link"])
def test_published_wording_rechecks_evidence_before_apply(runtime, published_feedback, change):
    args = published_feedback
    original = _served(runtime)
    preview = recover_published_wording(runtime.repo, runtime.article_id, **args)
    with runtime.repo.connect() as conn:
        if change == "generation":
            conn.execute("UPDATE canonical_articles SET request_generation=request_generation+1 WHERE canonical_article_id=%s",
                         (runtime.article_id,))
        elif change == "attempt":
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET response_hash=repeat('0',64)
                            WHERE source_fetch_job_id=%s""", (args["expected_job_id"],))
        else:
            conn.execute("""UPDATE canonical_article_inline_link_bindings SET target_ref_sha256=repeat('0',64)
                            WHERE canonical_article_revision_id=%s""", (args["expected_published_revision_id"],))
    before, links = all_rows(runtime.repo), _links(runtime)
    with pytest.raises(ValueError, match="^PUBLISHED_WORDING_STALE$" if change == "generation" else None):
        recover_published_wording(runtime.repo, runtime.article_id, **args, apply=True,
                                  expected_repaired_hash=preview["repaired_document_hash"])
    assert all_rows(runtime.repo) == before and _links(runtime) == links
    assert _served(runtime) == original and runtime.counters()["model"] == 0
