"""Editorial replay of two historical held selectors using only archived alternatives."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from autodata_ingestion import held_draft, held_rewrite, procedure_rewrite as rewrite, retained_held_patch as repair
from autodata_ingestion.article_document import project_ordered_document
from autodata_ingestion.article_lifecycle_types import (
    HELD_EDIT_PROFILE, HELD_PASSAGE_FORMAT, HELD_PATCH_PROFILE, HELD_REWRITE_PROFILE, NORMALIZATION_VERSION, digest_json,
)
from autodata_ingestion.openai_terra import OPENAI_MODEL
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from test_held_rewrite import _ACCEPTED, _EXTRA_SOURCE, _PUBLISHED, _REPLACEMENT, _SOURCE, _TORQUE, _proposals
from test_held_scope_repair import _model_legend_edit
from test_held_wording_repair import _FIT, _INSTALL, _SELECTED, _edit
from test_procedure_rewrite_full import document


_COVER = "/blocks/0/text"
_SEAL = "/blocks/1/text"
_FILTER = "/blocks/2/text"
_UNCHANGED = "REWRITE_UNCHANGED"


def _archive(profile):
    prefix = "Note: " if profile == HELD_PATCH_PROFILE else ""
    source = document(_SOURCE, prefix + _EXTRA_SOURCE, _INSTALL, _TORQUE)
    wrong = "Remove the filter from the pump."
    previous = _proposals(_PUBLISHED, prefix + "Install the seal.", wrong)
    patch = held_draft.patch_plan(source, {"introduction": "Pump cover and filter service.", **previous})
    if profile == HELD_PATCH_PROFILE:
        expected = {"prior_rewrite_profile": HELD_REWRITE_PROFILE, "patch": patch}
        raw = _proposals(_SELECTED, prefix + _ACCEPTED, wrong)
    else:
        codes = {path: set() for path in patch["targets"]}
        draft, rejected = held_draft._select_patch(
            source, previous, patch, published_labels=None, publication_scope=True, pooled=True,
            localize=True, failures_by_path=codes,
        )
        expected = {
            "prior_rewrite_profile": HELD_PATCH_PROFILE, "draft_format": HELD_PASSAGE_FORMAT,
            **held_rewrite._rejected_edit_plan(source, draft, rejected, codes),
        }
        raw = _proposals(_ACCEPTED, wrong)
    expected.update(prior_job_id=str(uuid4()), prior_generation=2, source_observation_id=str(uuid4()),
                    source_hash=digest_json(source))
    marker = deepcopy(expected)
    expected["patch"] = held_draft.bind_selection(expected["patch"])
    # The archived v9 prompt included only the failed rows. Its ancestor now
    # also identifies the remaining wording overlap during replay.
    if profile == HELD_EDIT_PROFILE:
        assert marker.pop("wording_paths") == [_COVER]
        marker["patch"]["targets"] = marker["rejected_paths"]
    return source, expected, marker, raw


@pytest.fixture(params=[HELD_PATCH_PROFILE, HELD_EDIT_PROFILE])
def archive(request, monkeypatch):
    profile = request.param
    source, expected, marker, raw = _archive(profile)
    context = rewrite.rewrite_prompt_context(profile, {"source_bound_rewrite": marker}, None)
    client = SimpleNamespace(_model=OPENAI_MODEL, complete_json=lambda prompt: raw)
    failure = rewrite.rewrite_ordered_document(source, client=client, context=context, profile_version=profile)
    assert failure.error_code == _UNCHANGED and failure.document == source
    job, revision, vehicle = uuid4(), uuid4(), uuid4()
    binding = {
        "canonical_article_id": uuid4(), "source_revision_id": uuid4(), "transformation_key": "fixture",
        "rewrite_profile_version": profile, "normalization_version": NORMALIZATION_VERSION,
    }
    owner = {"provider_slug": "bankone", "source_vehicle_ref": "vehicle", "source_article_ref": "article"}
    article = {
        **owner, "canonical_article_id": binding["canonical_article_id"], "vehicle_id": vehicle,
        "current_source_revision_id": binding["source_revision_id"], "target_normalization_version": NORMALIZATION_VERSION,
        "descriptor_source_snapshot_id": uuid4(), "current_canonical_revision_id": None,
    }
    prior = {
        **binding, **owner, "job_kind": "article", "canonical_vehicle_id": vehicle, "source_fetch_job_id": job,
        "status": "dead_letter", "phase": "validating", "error_code": _UNCHANGED, "request_generation": 3,
        "lease_owner": None, "lease_expires_at": None, "lease_token": 1, "next_attempt_at": None,
        "retryable": False, "retry_count": 1, "max_attempts": 1,
        "checkpoint": {
            "candidate_revision_id": str(revision), "normalized_document": source, "normalized_hash": failure.input_hash,
            "source_bound_rewrite": marker, "rewrite_error_code": _UNCHANGED,
        },
    }
    attempt = {
        "source_fetch_job_id": job, "canonical_article_revision_id": revision, "rewrite_attempt_id": uuid4(),
        "status": "failed", "error_code": _UNCHANGED, "input_hash": failure.input_hash, "prompt_hash": failure.prompt_hash,
        "response": raw, "response_hash": digest_json(raw), "provider": "openai", "model": OPENAI_MODEL,
        "profile_version": profile, "attempt_number": 1, "lease_token": 1, "dispatched_at": 1, "completed_at": 2,
    }
    candidate = {
        **binding, "canonical_article_revision_id": revision, "canonical_document": source,
        "normalized_source_document": source, "normalized_source_hash": failure.input_hash,
        "rewrite_result_hash": failure.output_hash, "model_metadata": failure.model_metadata,
        "status": "building", "published_at": None, "review_status": "UNREVIEWED",
        "validation_hash": digest_json({}), "validation_report": {},
        **{f"canonical_{key}": value for key, value in project_ordered_document(source).items()},
    }
    captured = {
        "source_observation_id": marker["source_observation_id"], "source_fingerprint": "fixture",
        "projection_version": "source-projection-v1",
    }
    monkeypatch.setattr(held_rewrite, "_binding", lambda *args: (expected, binding["transformation_key"]))
    monkeypatch.setattr(repair, "_source_evidence", lambda *args, **kwargs: captured)
    monkeypatch.setattr(repair, "normalize_captured_document", lambda row: source)

    def rebuild(edits):
        cur = Mock()
        cur.execute.return_value.fetchone.side_effect = [{}, candidate, None]
        cur.execute.return_value.fetchall.return_value = [attempt]
        return repair._rebuild(cur, article, prior, lock=False, wording_edits=edits)

    selected = _SELECTED if profile == HELD_PATCH_PROFILE else _PUBLISHED
    edits = {_FILTER: _edit(_INSTALL, _INSTALL, _FIT), _COVER: _edit(_SOURCE, selected, _REPLACEMENT)}
    return rebuild, prior, candidate, attempt, edits


def test_replay_keeps_accepted_rows_and_requires_both_the_failed_slot_and_the_overlap(archive):
    rebuild, prior, candidate, attempt, edits = archive
    before = deepcopy((prior, candidate, attempt, edits))
    legacy = prior["rewrite_profile_version"] == HELD_PATCH_PROFILE
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        rebuild({_COVER: edits[_COVER]})
    with pytest.raises(QualityHold, match=WORDING_LOW):
        rebuild({_FILTER: edits[_FILTER]})
    plan = rebuild(edits)
    assert plan.evidence == rebuild(edits).evidence
    assert plan.evidence["paths"] == [_COVER, _FILTER] and plan.evidence["rejected_paths"] == [_FILTER]
    assert plan.evidence["guard_version"] == ("full-prose-auto-prompt-v61" if legacy else "full-prose-auto-prompt-v55")
    assert plan.evidence["archived_attempt"]["response_hash"] == digest_json(attempt["response"])
    assert plan.evidence["prior_checkpoint_hash"] == digest_json(prior["checkpoint"])
    assert plan.evidence["new_model_dispatches"] == 0 and plan.validation.passed
    accepted = "Note: " + _ACCEPTED if legacy else _ACCEPTED
    assert [row["text"] for row in plan.reply["replacements"]] == [_REPLACEMENT, accepted, _FIT, _TORQUE]
    original = prior["checkpoint"]["normalized_document"]["blocks"][1]["text"]
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        rebuild({**edits, _SEAL: _edit(original, accepted, "Check the seal for cracks.")})
    assert (prior, candidate, attempt, edits) == before


def test_replay_rejects_unbound_edits_and_changed_history(archive, monkeypatch):
    rebuild, prior, candidate, attempt, edits = archive
    marker = prior["checkpoint"]["source_bound_rewrite"]
    for item, key, value in (
        (edits[_COVER], "prior_sha256", "0" * 64), (edits[_FILTER], "source_sha256", "0" * 64),
        (prior, "lease_token", 2), (prior, "phase", "publishing"), (prior, "retry_count", 2),
        (prior, "rewrite_profile_version", HELD_REWRITE_PROFILE), (prior, "error_code", "REWRITE_DIRECTION_MUTATION"),
        (marker, "draft_format", "held-passages-v2"), (marker, "prior_job_id", "bad"),
        (marker, "source_observation_id", str(uuid4())), (attempt, "response_hash", "0" * 64),
        (attempt, "source_fetch_job_id", uuid4()), (attempt, "prompt_hash", "0" * 64),
        (candidate, "status", "validated"), (candidate, "validation_hash", "0" * 64),
        (candidate["model_metadata"], "prompt_version", "full-prose-auto-prompt-v75"),
    ):
        with monkeypatch.context() as changed, pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            changed.setitem(item, key, value)
            rebuild(edits)
    if prior["rewrite_profile_version"] == HELD_EDIT_PROFILE:
        with monkeypatch.context() as changed, pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
            changed.setitem(marker, "wording_paths", [_COVER])
            rebuild(edits)
    attempt["response"]["rewrites"][-1]["candidates"] = [_FIT] * 3
    attempt["response_hash"] = digest_json(attempt["response"])
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        rebuild(edits)


def test_model_legend_remains_bound_to_its_dedicated_recovery():
    source, raw, context = _model_legend_edit()
    with pytest.raises(ValueError, match="^HELD_PATCH_RECOVERY_INVALID$"):
        repair._failed_selection(source, raw, HELD_EDIT_PROFILE, context, prompt_version="full-prose-auto-prompt-v55")
    _, paths = repair._recover_model_legend(source, raw, context)
    assert len(paths) == 3
