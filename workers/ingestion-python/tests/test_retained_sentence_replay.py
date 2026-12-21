"""Replay a failed two-round correction with no candidate or further delivery."""
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from autodata_ingestion import held_rewrite, retained_held_patch as repair
from autodata_ingestion.article_lifecycle_types import (
    HELD_REWRITE_PROFILE, NORMALIZATION_VERSION, SOURCE_BOUND_CORRECTION_PROFILE, digest_json,
)
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.procedure_rewrite_sentence_correction import (
    TERRA_SENTENCE_CORRECTION_METHOD, correct_sentence_draft,
)
from test_held_rewrite import _ACCEPTED, _EXTRA_SOURCE, _REPLACEMENT, _SOURCE
from test_held_wording_repair import _edit
from test_procedure_rewrite_full import document, response


_COVER = "/blocks/0/text"
_SEAL = "/blocks/1/text"


def _saved_rounds(source, previous, job_id):
    rounds = []

    def collect(prompt):
        reply = {"rewrites": [{"slot": 1, "candidates": [_SOURCE] * 3}]}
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


@pytest.mark.parametrize("prior_text", [_SOURCE, "Remove the cover from the pump first."])
def test_sentence_edits_require_every_rejection_and_the_original_transcript(monkeypatch, prior_text):
    source = document(_SOURCE, _EXTRA_SOURCE)
    previous = response(prior_text, _ACCEPTED, introduction="Pump cover removal and seal inspection.")
    job_id = uuid4()
    rounds, replay = _saved_rounds(source, previous, job_id)
    assert replay.error_code in {"REWRITE_PROSE_TOO_SIMILAR", "REWRITE_UNCHANGED"}
    archived = deepcopy(rounds)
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
        {**binding, "preserve_notes": False}, {"response": previous},
    ))
    monkeypatch.setattr(repair, "_source_evidence", lambda *args, **kwargs: captured)
    monkeypatch.setattr(repair, "normalize_captured_document", lambda row: source)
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
