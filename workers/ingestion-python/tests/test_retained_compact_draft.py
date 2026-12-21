"""Reproduce a pre-compact v3 wording hold and its failed ordinal v5 draft."""

from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from autodata_ingestion import (
    article_lifecycle_store as store, held_draft, held_rewrite, procedure_normalize, procedure_rewrite_auto as auto,
    procedure_rewrite_sentence_correction as sentence, retained_held_patch as repair, source_job_persistence,
)
from autodata_ingestion.article_document import project_ordered_document
from autodata_ingestion.article_lifecycle_types import (
    HELD_REWRITE_PROFILE, NORMALIZATION_VERSION, SOURCE_BOUND_CORRECTION_PROFILE, digest_json,
)
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.retained_compact_draft import select_compact_draft, verify_compact_parent
from autodata_ingestion.workshop_quality import WORDING_LOW, assess_workshop_revision
from test_held_rewrite import _ACCEPTED, _EXTRA_SOURCE, _PUBLISHED, _REPLACEMENT, _SOURCE, _proposals
from test_held_scope_repair import _COMPACT
from test_held_wording_repair import _edit
from test_procedure_rewrite_full import document, response


_ORIGINAL, _CORRECT = next(iter(_COMPACT.items()))
_SIDE = "/blocks/0/text"
_SEAL = "/blocks/1/text"
_VERSION = "full-prose-auto-prompt-v55"
_DIRECTION = "REWRITE_DIRECTION_MUTATION"
_INVALID = "^HELD_PATCH_RECOVERY_INVALID$"


def _reply():
    raw = {"introduction": response()["introduction"], **_proposals(_CORRECT, _EXTRA_SOURCE, _REPLACEMENT)}
    # The first failure was a compact direction. A later passage had three different errors.
    raw["rewrites"][1]["candidates"] = [_EXTRA_SOURCE, "Install the seal.", "Inspect the rear seal for cracks."]
    return raw


@pytest.fixture
def archive(monkeypatch, request):
    budget, method = getattr(request, "param", (2, sentence.TERRA_SENTENCE_CORRECTION_METHOD))
    source = document(_ORIGINAL, _EXTRA_SOURCE, _SOURCE)
    previous = response(_CORRECT, _ACCEPTED, _PUBLISHED)
    fingerprint = digest_json(source)
    article = {
        "canonical_article_id": uuid4(), "vehicle_id": uuid4(), "current_source_revision_id": uuid4(),
        "target_normalization_version": NORMALIZATION_VERSION, "source_vehicle_ref": "car",
        "provider_slug": "bankone", "source_article_ref": "fixture", "descriptor_source_snapshot_id": uuid4(),
    }
    captured = {
        "source_fingerprint": fingerprint, "projection_version": "source-projection-v1",
        "source_observation_id": uuid4(), "source_fetch_job_id": uuid4(), "request_generation": 0,
    }

    def job(profile, generation, status, phase, error):
        return {
            "job_kind": "article", "source_fetch_job_id": uuid4(), "canonical_vehicle_id": article["vehicle_id"],
            **{key: article[key] for key in (
                "canonical_article_id", "source_vehicle_ref", "source_article_ref", "provider_slug",
            )},
            "source_revision_id": article["current_source_revision_id"], "normalization_version": NORMALIZATION_VERSION,
            "rewrite_profile_version": profile, "transformation_key": held_rewrite._key(article, captured, profile),
            "request_generation": generation, "retryable": False, "retry_count": 1, "max_attempts": 1,
            "next_attempt_at": None, "lease_owner": None, "lease_token": 1, "lease_expires_at": None,
            "status": status, "phase": phase, "error_code": error,
            "checkpoint": {"normalized_document": source, "normalized_hash": fingerprint},
        }

    def candidate(job, doc, metadata, status, report):
        revision = uuid4()
        job["checkpoint"]["candidate_revision_id"] = str(revision)
        return {
            **{field: job[field] for field in ("canonical_article_id", "source_revision_id", "normalization_version",
                                               "rewrite_profile_version", "transformation_key")},
            "canonical_article_revision_id": revision, "normalized_source_document": source,
            "normalized_source_hash": fingerprint, "canonical_document": doc, "rewrite_result_hash": digest_json(doc),
            "validation_report": report, "validation_hash": digest_json(report), "model_metadata": metadata,
            "review_status": "UNREVIEWED", "status": status, "published_at": None,
            **{f"canonical_{key}": value for key, value in project_ordered_document(doc).items()},
        }

    def attempt(job, number, prompt, reply, *, error=None):
        return {
            "rewrite_attempt_id": uuid4(), "source_fetch_job_id": job["source_fetch_job_id"],
            "attempt_number": number, "lease_token": 1, "status": "failed" if error else "succeeded",
            "error_code": error, "dispatched_at": 1, "completed_at": 2, "canonical_article_revision_id": None,
            "provider": "openai", "model": OPENAI_MODEL, "profile_version": job["rewrite_profile_version"],
            "input_hash": fingerprint, "prompt_hash": sha256(prompt.encode()).hexdigest(),
            "response": reply, "response_hash": digest_json(reply),
        }

    parent = job(SOURCE_BOUND_CORRECTION_PROFILE, 1, "needs_review", "publishing", WORDING_LOW)
    binding = {
        "version": 2, "correction_method": method, "model_call_budget": budget,
        "prior_job_id": str(captured["source_fetch_job_id"]), "prior_generation": 0,
        "first_draft_observation_id": str(captured["source_observation_id"]),
        "source_revision_id": str(parent["source_revision_id"]),
    }
    parent["checkpoint"]["source_bound_rewrite"] = binding
    rounds = []

    def complete(prompt):
        payload = json.loads(prompt)
        rows = payload.get("passages") or payload["statements"]
        assert rows[0]["directions"] == ["rear"]
        reply = _proposals(_CORRECT.replace("left", "lefthand"), _PUBLISHED)
        rounds.append(attempt(parent, len(rounds) + 1, prompt, reply))
        return reply

    with auto.legacy_direction_spelling():
        correction = sentence.correct_sentence_draft(
            source, previous, complete_json=complete, model_call_budget=budget, correction_method=method,
        )
        assert len(rounds) == budget and correction.error_code is None
        validation = auto.validate_auto(
            source, correction.document, response=correction.response, prompt_version=_VERSION,
            profile_version=SOURCE_BOUND_CORRECTION_PROFILE,
        )
    assert validation.passed
    validated = candidate(parent, correction.document, {
        "model": OPENAI_MODEL, "provider": "openai", "model_lease_token": 1, "correction_evidence": correction.evidence,
        "transformation_method": binding["correction_method"], "profile_version": SOURCE_BOUND_CORRECTION_PROFILE,
    }, "validated", validation.report)
    revision = validated["canonical_article_revision_id"]
    rounds[-1]["canonical_article_revision_id"] = revision
    parent["checkpoint"].update(validation_hash=validated["validation_hash"],
                                workshop_quality=assess_workshop_revision(source, correction.document, revision))

    held = job(HELD_REWRITE_PROFILE, 2, "dead_letter", "validating", _DIRECTION)
    held["checkpoint"]["rewrite_error_code"] = _DIRECTION
    prompt = held_draft.build_held_prompt(source, phrase_guidance=False)
    failed = attempt(held, 1, prompt, _reply(), error=_DIRECTION)
    metadata = {key: failed[key] for key in ("model", "provider", "profile_version", "prompt_hash")}
    building = candidate(held, source, metadata, "building", {})
    failed["canonical_article_revision_id"] = building["canonical_article_revision_id"]

    # Stand in for the source catalog and first draft only. Replay both actual correction exchanges.
    allowed = Mock(return_value=True)
    monkeypatch.setattr(source_job_persistence, "source_bound_rewrite_source_allowed", allowed)
    monkeypatch.setattr(held_rewrite, "source_bound_rewrite_source_allowed", allowed)
    monkeypatch.setattr(procedure_normalize, "normalize_captured_document", lambda row: source)
    monkeypatch.setattr(repair, "_source_evidence", lambda *args, **kwargs: captured)
    monkeypatch.setattr(repair, "normalize_captured_document", lambda row: source)
    monkeypatch.setattr(store, "_bound_correction_draft", lambda *args: (
        {**binding, "preserve_notes": False}, {"response": previous, "guard_version": _VERSION},
    ))

    def execute(sql, params):
        assert sql.lstrip().startswith("SELECT")
        result = Mock()
        if "FROM canonical_article_rewrite_attempts" in sql:
            result.fetchall.return_value = rounds if params[0] == parent["source_fetch_job_id"] else [failed]
        elif "FROM canonical_article_revisions" in sql:
            result.fetchone.return_value = validated if params[0] == parent["transformation_key"] else building
        elif "FROM canonical_article_reviews" in sql:
            result.fetchone.return_value = None
        elif "JOIN canonical_article_revisions" in sql:
            assert str(params[0]) == str(parent["source_fetch_job_id"])
            result.fetchone.return_value = {
                "error_code": parent["error_code"], "model_metadata": validated["model_metadata"],
            }
        elif "FROM source_fetch_jobs" in sql:
            assert params[0] == parent["source_fetch_job_id"]
            result.fetchone.return_value = parent
        else:
            assert "FROM canonical_article_source_revisions" in sql
            result.fetchone.return_value = captured
        return result

    cur = Mock(execute=execute)
    with auto.legacy_direction_spelling():
        marker, _ = held_rewrite._binding(cur, article, parent, HELD_REWRITE_PROFILE)
    held["checkpoint"]["source_bound_rewrite"] = marker
    return SimpleNamespace(cur=cur, article=article, held=held, marker=marker, building=building, failed=failed,
                           parent=parent, validated=validated, rounds=rounds, allowed=allowed, source=source)


def test_only_archive_verification_uses_the_historical_spelling(archive):
    a = archive
    with pytest.raises(ValueError, match="^REWRITE_CORRECTION_EVIDENCE_INVALID$"):
        held_rewrite._verify_held_binding(a.cur, a.held, a.article)
    with pytest.raises(ValueError, match="^HELD_REWRITE_EVIDENCE_INVALID$"):
        held_rewrite._verify_rejected_draft(a.held, a.building, a.failed)
    # Prompt bytes from the pre-compact grammar at 92e626d.
    assert [row["prompt_hash"] for row in [*a.rounds, a.failed]] == [
        "c4122ba4b3b7d127097c51580b1153168b960d7954b52e40f4bd4e4376c45474",
        "3b4835f79ac37a8aa6ca0dfa3dbd83c38ef96d1ff162238b324df9ecab86bbcc",
        "1b6bebe9dcab98afa2d0f63103e93cc8e8e3ce4645b9db56846caff5ed640b5b",
    ]
    saved = a.held, a.marker, a.building, a.failed, a.validated, a.rounds
    before = deepcopy(saved)
    assert verify_compact_parent(a.cur, a.article, a.held) == (a.building, a.failed)
    assert verify_compact_parent(a.cur, a.article, a.held, lock=True) == (a.building, a.failed)
    draft, rejected = select_compact_draft(a.source, a.failed["response"], prompt_version=_VERSION)
    assert rejected == {_SEAL}
    assert [row["text"] for row in draft["replacements"]] == [_CORRECT, _EXTRA_SOURCE, _REPLACEMENT]
    assert saved == before


@pytest.mark.parametrize("archive", [
    (1, sentence.TERRA_SENTENCE_CORRECTION_METHOD), (2, sentence.MISSING_PROSE_CORRECTION_METHOD),
], indirect=True)
def test_valid_holds_with_other_round_counts_or_methods_are_out_of_scope(archive):
    with pytest.raises(ValueError, match=_INVALID):
        verify_compact_parent(archive.cur, archive.article, archive.held)


def test_archive_rejects_changed_evidence_or_rights(archive, monkeypatch):
    a = archive
    for row, field, wrong in (
        (a.held, "rewrite_profile_version", SOURCE_BOUND_CORRECTION_PROFILE), (a.held, "phase", "publishing"),
        (a.held, "error_code", "REWRITE_UNCHANGED"), (a.marker, "prior_evidence_hash", "0" * 64),
        (a.marker, "prior_rewrite_profile", HELD_REWRITE_PROFILE), (a.parent, "error_code", _DIRECTION),
        (a.rounds[0], "prompt_hash", "0" * 64), (a.rounds[1], "response_hash", "0" * 64),
        (a.rounds[0], "status", "failed"), (a.rounds[1], "canonical_article_revision_id", None),
        (a.validated, "status", "building"), (a.validated["model_metadata"], "transformation_method", "invalid"),
        (a.building, "status", "validated"), (a.building["model_metadata"], "prompt_version", _VERSION),
        (a.failed, "response_hash", "0" * 64), (a.failed, "attempt_number", 2), (a.failed, "error_code", None),
    ):
        with monkeypatch.context() as changed, pytest.raises(ValueError, match=_INVALID):
            changed.setitem(row, field, wrong)
            verify_compact_parent(a.cur, a.article, a.held)
        assert auto._direction_labels("rear lefthand") == ("rear left",)
    a.allowed.return_value = False
    with pytest.raises(ValueError, match=_INVALID):
        verify_compact_parent(a.cur, a.article, a.held)


def test_rehashing_a_new_prompt_or_successful_draft_cannot_prove_the_old_failure(archive):
    a = archive
    modern = sha256(held_draft.build_held_prompt(a.source).encode()).hexdigest()
    assert modern != a.failed["prompt_hash"]
    old_hash = a.failed["prompt_hash"]
    a.failed["prompt_hash"] = a.building["model_metadata"]["prompt_hash"] = modern
    with pytest.raises(ValueError, match=_INVALID):
        verify_compact_parent(a.cur, a.article, a.held)
    a.failed["prompt_hash"] = a.building["model_metadata"]["prompt_hash"] = old_hash
    raw = a.failed["response"]
    raw.update(_proposals(_CORRECT.replace("left", "lefthand"), _ACCEPTED, _REPLACEMENT))
    a.failed["response_hash"] = digest_json(raw)
    with pytest.raises(ValueError, match=_INVALID):
        verify_compact_parent(a.cur, a.article, a.held)


def test_rebuild_applies_only_the_reviewed_placeholder_and_replays_its_evidence(archive):
    a = archive
    edits = {_SEAL: _edit(_EXTRA_SOURCE, _EXTRA_SOURCE, _ACCEPTED)}
    saved = a.held, a.failed, a.building, a.validated, a.rounds, edits
    before = deepcopy(saved)
    preview = repair._rebuild(a.cur, a.article, a.held, lock=False, wording_edits=edits)
    locked = repair._rebuild(a.cur, a.article, a.held, lock=True, wording_edits=edits)
    assert preview == locked and preview.validation.passed
    assert preview.reply == response(_CORRECT, _ACCEPTED, _REPLACEMENT)
    assert [row["text"] for row in preview.document["blocks"][1:]] == [_CORRECT, _ACCEPTED, _REPLACEMENT]
    proof = preview.evidence
    assert proof["guard_version"] == _VERSION and proof["prior_error_code"] == _DIRECTION
    assert proof["paths"] == proof["rejected_paths"] == [_SEAL]
    assert proof["prior_draft_hash"] == digest_json(response(_CORRECT, _EXTRA_SOURCE, _REPLACEMENT))
    assert proof["archived_attempt"]["response_hash"] == digest_json(a.failed["response"])
    assert proof["repaired_document_hash"] == digest_json(preview.document)
    assert proof["repaired_response_hash"] == digest_json(preview.reply)
    assert proof["wording_edits"] == edits and proof["new_model_dispatches"] == 0
    assert saved == before


def test_rebuild_rejects_unbound_edits_and_rehashed_side_swaps(archive, monkeypatch):
    a = archive
    edits = {_SEAL: _edit(_EXTRA_SOURCE, _EXTRA_SOURCE, _ACCEPTED)}

    def rebuild(changes):
        return repair._rebuild(a.cur, a.article, a.held, lock=False, wording_edits=changes)

    for row, key, value in (
        (a.held, "lease_token", 2), (a.marker, "prior_evidence_hash", "0" * 64),
        (edits[_SEAL], "source_sha256", "0" * 64), (edits[_SEAL], "prior_sha256", "0" * 64),
    ):
        with monkeypatch.context() as changed, pytest.raises(ValueError, match=_INVALID):
            changed.setitem(row, key, value)
            rebuild(edits)
    with pytest.raises(ValueError, match=_INVALID):
        rebuild({})
    with pytest.raises(ValueError, match="^REWRITE_DIRECTION_MUTATION$"):
        rebuild({_SEAL: _edit(_EXTRA_SOURCE, _EXTRA_SOURCE, _ACCEPTED.replace("the seal", "the rear seal"))})

    # The archived first rejection still reproduces. Current selection must reopen the swapped side as well.
    a.failed["response"]["rewrites"][0]["candidates"] = [_CORRECT.replace("left", "right")] * 3
    a.failed["response_hash"] = digest_json(a.failed["response"])
    with pytest.raises(ValueError, match=_INVALID):
        rebuild(edits)


def test_selection_checks_swapped_sides_and_requires_current_review_targets():
    source = document(_ORIGINAL, _EXTRA_SOURCE, _SOURCE)
    raw = _reply()
    with auto.legacy_direction_spelling(), pytest.raises(ValueError, match=_INVALID):
        select_compact_draft(source, raw, prompt_version=_VERSION)
    with pytest.raises(ValueError, match=_INVALID):
        select_compact_draft(source, raw, prompt_version=auto._NOTE_LABEL_PROMPT_VERSION)
    raw["rewrites"][1]["candidates"] = [_ACCEPTED] * 3
    with pytest.raises(ValueError, match=_INVALID):
        select_compact_draft(source, raw, prompt_version=_VERSION)
    raw["rewrites"][0]["candidates"] = [_CORRECT.replace("left", "right")] * 3
    draft, rejected = select_compact_draft(source, raw, prompt_version=_VERSION)
    assert rejected == {_SIDE}
    assert draft["replacements"][0]["text"] == _ORIGINAL
