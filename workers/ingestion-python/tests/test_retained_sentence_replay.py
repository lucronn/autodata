"""Replay a failed two-round correction with no candidate or further delivery."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from autodata_ingestion import (
    held_rewrite, procedure_rewrite_auto as auto, procedure_rewrite_full as full, retained_held_patch as repair,
)
from autodata_ingestion.article_lifecycle_types import (
    HELD_REWRITE_PROFILE, NORMALIZATION_VERSION, SOURCE_BOUND_CORRECTION_PROFILE, digest_json,
)
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.procedure_rewrite_sentence_correction import (
    TERRA_SENTENCE_CORRECTION_METHOD, correct_sentence_draft,
)
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW, require_workshop_revision
from test_held_rewrite import _ACCEPTED, _EXTRA_SOURCE, _PUBLISHED, _REPLACEMENT, _SOURCE
from test_held_wording_repair import _edit
from test_procedure_rewrite_full import document, response


_COVER = "/blocks/0/text"
_SEAL = "/blocks/1/text"


def _saved_rounds(source, previous, job_id):
    rounds = []

    def collect(prompt):
        request = json.loads(prompt)
        targets = request.get("passages") or request["statements"]
        reply = {"rewrites": [
            {"slot": target["slot"], "candidates": [target.get("source") or target["statement"]] * 3}
            for target in targets
        ]}
        rounds.append({
            "source_fetch_job_id": job_id, "rewrite_attempt_id": uuid4(), "canonical_article_revision_id": None,
            "profile_version": SOURCE_BOUND_CORRECTION_PROFILE, "attempt_number": len(rounds) + 1, "lease_token": 1,
            "status": "succeeded", "error_code": None, "provider": "openai", "model": OPENAI_MODEL,
            "dispatched_at": 1, "completed_at": 2, "input_hash": digest_json(source),
            "prompt_hash": sha256(prompt.encode()).hexdigest(), "response": reply, "response_hash": digest_json(reply),
        })
        return reply

    replay = correct_sentence_draft(
        source, previous, complete_json=collect, model_call_budget=2, correction_method=TERRA_SENTENCE_CORRECTION_METHOD,
    )
    assert replay.document is None and len(rounds) == 2
    return rounds, replay


def _archive(monkeypatch, source, previous):
    job_id = uuid4()
    rounds, replay = _saved_rounds(source, previous, job_id)
    assert replay.error_code in {"REWRITE_PROSE_TOO_SIMILAR", "REWRITE_UNCHANGED"}
    identity = {"provider_slug": "bankone", "source_vehicle_ref": "vehicle", "source_article_ref": "article",
                "canonical_article_id": uuid4()}
    article = {
        **identity, "vehicle_id": uuid4(), "current_source_revision_id": uuid4(),
        "target_normalization_version": NORMALIZATION_VERSION, "descriptor_source_snapshot_id": uuid4(),
    }
    captured = {"source_fingerprint": "f" * 64, "projection_version": "source-projection-v1", "source_observation_id": uuid4(),
                "source_fetch_job_id": uuid4(), "request_generation": 0}
    binding = {"model_call_budget": 2, "correction_method": TERRA_SENTENCE_CORRECTION_METHOD}
    prior = {
        **identity, "job_kind": "article", "canonical_vehicle_id": article["vehicle_id"],
        "source_fetch_job_id": job_id, "source_revision_id": article["current_source_revision_id"],
        "status": "dead_letter", "phase": "rewriting", "error_code": replay.error_code, "lease_owner": None,
        "lease_expires_at": None, "heartbeat_at": None, "lease_token": 1, "retry_count": 1, "max_attempts": 1,
        "retryable": False, "next_attempt_at": None, "request_generation": 2,
        "normalization_version": NORMALIZATION_VERSION, "rewrite_profile_version": SOURCE_BOUND_CORRECTION_PROFILE,
        "transformation_key": held_rewrite._key(article, captured, SOURCE_BOUND_CORRECTION_PROFILE),
        "checkpoint": {"normalized_document": source, "normalized_hash": digest_json(source),
                       "source_bound_rewrite": binding},
    }
    cur = Mock()

    def read(query, params):
        if "canonical_article_source_revisions" in query:
            return SimpleNamespace(fetchone=lambda: captured)
        if "canonical_article_rewrite_attempts" in query:
            assert params == (job_id,) and "FOR UPDATE" in query
            return SimpleNamespace(fetchall=lambda: rounds)
        assert "canonical_article_revisions" in query
        return SimpleNamespace(fetchone=lambda: None)

    cur.execute.side_effect = read
    monkeypatch.setattr(held_rewrite, "source_bound_rewrite_source_allowed", lambda *args, **kwargs: True)
    rights = Mock()
    monkeypatch.setattr(repair.store, "_require_source_bound_rewrite_rights", rights)
    monkeypatch.setattr(repair.store, "_bound_correction_draft", lambda *args: (
        {**binding, "preserve_notes": False}, {"response": previous, "guard_version": auto._PROSE_PROMPT_VERSION},
    ))
    monkeypatch.setattr(repair, "_source_evidence", lambda *args, **kwargs: captured)
    monkeypatch.setattr(repair, "normalize_captured_document", lambda row: source)
    return cur, article, prior, rounds, replay, rights


@pytest.mark.parametrize("prior_text", [_SOURCE, "Remove the cover from the pump first."])
def test_sentence_edits_require_every_rejection_and_the_original_transcript(monkeypatch, prior_text):
    source = document(_SOURCE, _EXTRA_SOURCE)
    previous = response(prior_text, _ACCEPTED, introduction="Pump cover removal and seal inspection.")
    cur, article, prior, rounds, replay, rights = _archive(monkeypatch, source, previous)
    archived = deepcopy(rounds)
    edits = {_COVER: _edit(_SOURCE, prior_text, _REPLACEMENT)}

    def rebuild(changes):
        return repair._rebuild(cur, article, prior, lock=True, wording_edits=changes)

    held_marker, _, _, _ = held_rewrite._binding_evidence(cur, article, prior, HELD_REWRITE_PROFILE, lock=True)
    plan = rebuild(edits)
    assert plan.validation.passed and plan.reply["replacements"][0]["text"] == _REPLACEMENT
    assert plan.reply["replacements"][1] == replay.response["replacements"][1]
    assert plan.evidence["rejected_paths"] == [_COVER]
    assert plan.evidence["prior_evidence_hash"] == held_marker["prior_evidence_hash"]
    assert plan.evidence["archived_attempts"] == repair.store._correction_round_bindings(archived)
    assert plan.evidence["new_model_dispatches"] == 0 and rebuild(edits).evidence == plan.evidence
    assert rounds == archived
    rights.assert_called_with(cur, prior, article)
    for changed in (None, {}, {_COVER: _edit(_SOURCE, "stale", _REPLACEMENT)},
                    {**edits, _SEAL: _edit(_EXTRA_SOURCE, _ACCEPTED, "Check the seal.")},
                    {_COVER: _edit(_SOURCE, prior_text, "Install the pump cover.")}):
        with pytest.raises(ValueError):
            rebuild(changed)
    for row in rounds:
        for key, value in (("prompt_hash", "0" * 64), ("response_hash", "0" * 64), ("status", "ambiguous"),
                           ("attempt_number", 3), ("canonical_article_revision_id", uuid4())):
            with monkeypatch.context() as changed:
                changed.setitem(row, key, value)
                with pytest.raises(ValueError):
                    rebuild(edits)
    rounds.pop()
    with pytest.raises(ValueError):
        rebuild(edits)


_TERMS = (
    "pump motor squeak rattle hum noise relay contact solenoid chatter clicks dirt filter hot cold warm corroded "
    "seal bracket leak flange return radiator valve squeal bearing cover oil fluid gear housing wheel cab driver "
    "hood rust pin plugs harness mirror trailer trim frame wind radio CD2"
)
_METADATA = ["/blocks/14/text", "/blocks/15/text", "/blocks/17/text"]


def _bulletin():
    source = document(
        _SOURCE, _EXTRA_SOURCE, *[f"Part {i}" for i in range(12)], "Additional SI Keywords", _TERMS, "table",
        "© 2025 Example Company. All Rights Reserved.",
    )
    for block in source["blocks"][2:14]:
        block.update(type="heading", level=2)
    table = source["blocks"][-2]
    table.update(type="table", rows=[["Part", "Reference"], ["Cover", "X9"]])
    del table["text"]
    previous = response(
        _PUBLISHED, _ACCEPTED, "Other SI search terms", ", ".join(_TERMS.split()),
        "© 2025 Example Company holds all rights.", introduction="Pump cover removal and seal inspection.",
    )
    for row, slot in zip(previous["replacements"], full.prose_slots(source, include_cell_blocks=True), strict=True):
        row.update(path=slot["path"], block_id=slot["block_id"])
    return source, previous


def test_archived_bulletin_restores_only_index_and_rights_after_original_v3_replay(monkeypatch):
    source, previous = _bulletin()
    cur, article, prior, rounds, replay, _ = _archive(monkeypatch, source, previous)
    saved = deepcopy((source, previous, rounds, replay.response))
    assert [row["prompt_hash"] for row in rounds] == [
        "e586bd8f545c0d7b99eabdde9d616af273abcadbda5ff61b3221d066d604658d",
        "5f4b9e480e46e401b7883e63d0f41f3c88035557b269c954f417a97ecc899b2a",
    ]
    edits = {_COVER: _edit(_SOURCE, _PUBLISHED, _REPLACEMENT)}

    def rebuild(changes):
        return repair._rebuild(cur, article, prior, lock=True, wording_edits=changes)

    plan = rebuild(edits)
    assert plan.evidence == rebuild(edits).evidence
    assert plan.evidence["guard_version"] == auto.BULLETIN_INDEX_GUARD
    assert plan.evidence["prior_guard_version"] == "full-prose-auto-prompt-v55"
    assert plan.evidence["retained_metadata_paths"] == _METADATA
    assert plan.evidence["rejected_paths"] == [_METADATA[1]]
    assert plan.evidence["paths"] == [_COVER, *_METADATA]
    assert plan.evidence["prior_draft_hash"] == digest_json(replay.response)
    assert plan.evidence["new_model_dispatches"] == 0
    assert plan.validation.passed
    assert plan.validation.report["validator_version"] == "full-prose-bulletin-index-replay-validator-v1"
    assert repair.reviewed_labels(source, plan.evidence) == {p: [full._get(source, p)] for p in _METADATA}
    with pytest.raises(ValueError, match="HELD_PATCH_RECOVERY_INVALID"):
        repair.reviewed_labels(source, {**plan.evidence, "retained_metadata_paths": [_COVER]})
    assert plan.validation.report["retained_paths"] == _METADATA
    assert plan.reply["replacements"][0]["text"] == _REPLACEMENT
    assert plan.reply["replacements"][1] == replay.response["replacements"][1]
    assert plan.document["blocks"][-2]["rows"] == source["blocks"][-2]["rows"]
    for row, path in zip(plan.reply["replacements"][2:], _METADATA, strict=True):
        assert row["action"] == "retain" and row["reason"]
        assert row["path"] == path and row["text"] == full._get(source, path)
    assert (source, previous, rounds, replay.response) == saved

    # The legacy scorer must keep charging this index when reproducing old receipts.
    with pytest.raises(QualityHold, match=WORDING_LOW):
        require_workshop_revision(source, plan.document, uuid4())
    labels = {path: [full._get(source, path)] for path in _METADATA}
    score = require_workshop_revision(source, plan.document, uuid4(), retained_labels=labels)
    assert score["phrases"] == score["new_phrases"] == 6
    for changes in (
        {}, {_COVER: _edit(_SOURCE, "stale", _REPLACEMENT)},
        {**edits, _SEAL: _edit(_EXTRA_SOURCE, _ACCEPTED, "Check the seal.")},
        {**edits, _METADATA[0]: _edit("Additional SI Keywords", "Other SI search terms", "Search index")},
        {_COVER: _edit(_SOURCE, _PUBLISHED, "Install the pump cover.")},
    ):
        with pytest.raises(ValueError):
            rebuild(changes)
    for path in _METADATA:
        changed = deepcopy(plan.document)
        full._set({"blocks": changed["blocks"][1:]}, path, full._get(source, path) + "!")
        with pytest.raises(ValueError, match="REWRITE_SERVICE_LABEL_MUTATION"):
            auto.require_current_publication_checks(source, changed, saved_prompt_version=auto.BULLETIN_INDEX_GUARD)
    with pytest.raises(ValueError, match="REWRITE_UNCHANGED"):
        auto.render_auto(source, plan.reply, prompt_version=auto._PROSE_PROMPT_VERSION)

    # A second publication pass applies today's measurements to a saved v55 document.
    with_units = deepcopy(source)
    with_units["blocks"][2]["text"] = "Surface area in cm²"
    candidate = auto.render_auto(with_units, plan.reply, prompt_version=auto.BULLETIN_INDEX_GUARD)
    auto.require_current_publication_checks(with_units, candidate, saved_prompt_version=auto.BULLETIN_INDEX_GUARD)


def test_bulletin_metadata_uses_relative_paths_and_preserves_authored_case():
    source, _ = _bulletin()
    source["blocks"].pop(1)
    source["blocks"][-3]["text"] = _TERMS + " high"
    source["blocks"][-1]["text"] = "© 2025 Example Company. All rights reserved."
    assert auto.bulletin_metadata_paths(source) == ["/blocks/13/text", "/blocks/14/text", "/blocks/16/text"]


@pytest.mark.parametrize("index, changes", [
    (0, {"text": "Additional SI Keywords"}),
    (14, {"text": "Additional SI Keywords and instructions"}),
    (14, {"type": "heading", "level": 2}),
    (15, {"text": _TERMS.replace("motor", "PUMP")}),
    (15, {"text": _TERMS.replace("motor", "WARNING")}),
    (15, {"text": _TERMS.replace("motor", "34")}),
    (15, {"text": _TERMS.replace("motor", "motor.")}),
    (15, {"text": _TERMS.replace("motor", "mόtor")}),
    (15, {"text": "Disconnect power before removing the end cover."}),
    (15, {"text": " ".join(f"term{i}" for i in range(53))}),
    (15, {"protected_text": True}),
    (16, {"rows": []}),
    (16, {"type": "heading"}),
    (17, {"text": "© 2025 Example Company. All Rights Reserved. Remove the pump."}),
])
def test_bulletin_guard_rejects_ambiguous_or_incomplete_metadata(index, changes):
    source, _ = _bulletin()
    source["blocks"][index].update(changes)
    assert not auto.bulletin_metadata_paths(source)


@pytest.mark.parametrize("stage", ["previous", "terminal"])
def test_bulletin_requires_exact_comma_insertions_in_both_bound_drafts(monkeypatch, stage):
    source, previous = _bulletin()
    cur, _, prior, _, replay, _ = _archive(monkeypatch, source, previous)
    failures = [{"path": _METADATA[1], "code": "REWRITE_UNCHANGED"}]
    draft = previous if stage == "previous" else replay.response
    draft["replacements"][3]["text"] = ", ".join(_TERMS.split()).upper()
    replay.evidence["prior_response_hash"] = digest_json(previous)
    replay.evidence["draft_hash"] = digest_json(replay.response)
    # The old word comparison also rejects case-only changes as unchanged.
    assert auto.failed_rewrite_passages(source, draft, prompt_version=auto._PROSE_PROMPT_VERSION) == failures
    with pytest.raises(ValueError, match="HELD_PATCH_RECOVERY_INVALID"):
        repair._restore_bulletin_metadata(cur, prior, source, replay, failures, _METADATA)
