"""A rejected v61 list reply is usable only with its original proof and explicit editorial changes."""

from copy import deepcopy

import pytest

from autodata_ingestion import held_rewrite, procedure_rewrite_auto as auto, retained_held_patch as repair
from autodata_ingestion.article_lifecycle_types import HELD_REWRITE_PROFILE, digest_json
from autodata_ingestion.procedure_rewrite_full import prose_slots
from test_held_rewrite import _ACCEPTED, _EXTRA_SOURCE, _REAR, _REPLACEMENT, _SOURCE, _TORQUE, _WRONG_SIDE
from test_held_wording_repair import _edit
from test_procedure_rewrite_full import Draft, document
import test_rollout_wording_repair as rollout


_OWNER = "01234567-89ab-4cde-8f01-23456789abcd:block:0000"
_BROKEN = _OWNER.replace("-4cde", "")
_MIDDLE = "/blocks/2/items/1"
_HOSE = "Inspect the hose for cracks."
_INVALID = "^HELD_PATCH_RECOVERY_INVALID$"


def _fixture():
    source = document(_SOURCE, _TORQUE, "List", "Note:", _HOSE)
    source["blocks"][2] = {
        "block_id": _OWNER, "type": "unordered_list", "source_order": 3,
        "items": [_EXTRA_SOURCE, *_REAR], "evidence_ids": ["fixture-evidence"],
    }
    first, last = _REAR
    previous = [
        "Take the rear pump cover off.", _TORQUE, "Install the seal.", "Check the pump's rear seal for damage.",
        _WRONG_SIDE[last], "Note:", "First, inspect the hose for cracks.",
    ]
    corrected = [_REPLACEMENT, _TORQUE, _ACCEPTED, _REAR[first], _REAR[last], "Note:", "Check for cracks in the hose."]
    rows, edits = [], {}
    for slot, text, change in zip(prose_slots(source), previous, corrected, strict=True):
        path = slot["path"]
        rows.append({
            "block_id": _BROKEN if path == _MIDDLE else slot["block_id"], "path": path,
            "action": "retain" if text == slot["text"] else "rewrite", "text": text, "reason": "Saved reason.",
        })
        if text != change:
            edits[path] = _edit(slot["text"], text, change)
    return source, {"introduction": "This procedure describes pump cover removal.", "replacements": rows}, edits


@pytest.fixture
def archive(monkeypatch):
    source, raw, edits = _fixture()
    client = Draft(raw)
    client._model = repair.OPENAI_MODEL
    monkeypatch.setattr(rollout, "document", lambda *args: source)
    monkeypatch.setattr(rollout, "Draft", lambda *args, **kwargs: client)
    archive = rollout._failed_archive(monkeypatch, None, "REWRITE_SLOT_MISMATCH")
    archive.edits = edits
    yield archive
    assert client.calls == 1


def _rebuild(archive, changes):
    return repair._rebuild(archive.cur, archive.article, archive.prior, lock=True, wording_edits=changes)


def test_verified_list_repair_binds_original_and_aligned_replies_and_rechecks_publication(archive, monkeypatch):
    [attempt] = archive.rounds
    saved = deepcopy((attempt, archive.candidate, archive.prior))
    plan = _rebuild(archive, archive.edits)
    archive.rights.assert_called_once_with(archive.cur, archive.prior, archive.article)
    assert plan.validation.passed and plan.evidence["new_model_dispatches"] == 0
    assert plan.evidence["prior_error_code"] == "REWRITE_SLOT_MISMATCH"
    assert plan.evidence["rejected_paths"] == sorted(archive.edits)
    assert plan.evidence["archived_attempt"]["response_hash"] == attempt["response_hash"]
    aligned = deepcopy(attempt["response"])
    aligned["replacements"][3]["block_id"] = _OWNER
    assert plan.evidence["prior_draft_hash"] == digest_json(aligned)
    assert plan.evidence["rollout"]["slot_repair"] == {
        "path": _MIDDLE, "received_block_id": _BROKEN, "source_block_id": _OWNER,
        "original_response_hash": attempt["response_hash"], "aligned_response_hash": digest_json(aligned),
        "passage_failures": [
            {"path": "/blocks/0/text", "code": "REWRITE_DIRECTION_MUTATION"},
            {"path": "/blocks/2/items/0", "code": "REWRITE_ACTION_MUTATION"},
            {"path": "/blocks/2/items/2", "code": "REWRITE_DIRECTION_MUTATION"},
            {"path": "/blocks/4/text", "code": "REWRITE_PROSE_TOO_SIMILAR"},
        ],
    }
    for row in aligned["replacements"]:
        if row["path"] in archive.edits:
            row["text"] = archive.edits[row["path"]]["text"]
    assert plan.reply == aligned
    evidence = deepcopy(plan.evidence)
    monkeypatch.setattr(repair, "_archived_held_parent", lambda *args, **kwargs: (archive.prior, evidence))
    job = {"request_generation": 1, "transformation_key": plan.key,
           "source_revision_id": archive.prior["source_revision_id"],
           "canonical_article_id": archive.prior["canonical_article_id"]}
    candidate = {"normalized_source_document": plan.source, "canonical_document": plan.document}
    args = archive.cur, job, archive.article, candidate
    assert repair.resolve_held_patch_recovery(*args).reply == plan.reply
    evidence["rollout"]["slot_repair"]["received_block_id"] = _OWNER
    with pytest.raises(ValueError, match=_INVALID):
        repair.resolve_held_patch_recovery(*args)
    assert (attempt, archive.candidate, archive.prior) == saved


def test_edit_required_on_damaged_slot_and_every_rejected_passage(archive):
    for path in archive.edits:
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(archive, {k: v for k, v in archive.edits.items() if k != path})
    for field in ("source_sha256", "prior_sha256"):
        changes = {**archive.edits, _MIDDLE: {**archive.edits[_MIDDLE], field: "0" * 64}}
        with pytest.raises(ValueError, match=_INVALID):
            _rebuild(archive, changes)
    wrong = {**archive.edits[_MIDDLE], "text": next(iter(_WRONG_SIDE.values()))}
    with pytest.raises(ValueError, match="^REWRITE_DIRECTION_MUTATION$"):
        _rebuild(archive, {**archive.edits, _MIDDLE: wrong})


def test_rollout_still_requires_rights_and_an_exact_rejected_parent(archive, monkeypatch):
    [attempt] = archive.rounds
    with pytest.raises(ValueError, match="^HELD_REWRITE_EVIDENCE_INVALID$"):
        held_rewrite._binding(archive.cur, archive.article, archive.prior, HELD_REWRITE_PROFILE)
    with pytest.raises(ValueError, match="^HELD_REWRITE_CANDIDATE_INVALID$"):
        held_rewrite._verify_rejected_candidate(archive.prior, archive.candidate, attempt)
    for row, field, value in (
        (attempt, "status", "succeeded"), (attempt, "response_hash", "0" * 64),
        (archive.candidate, "status", "validated"), (archive.prior["checkpoint"], "rewrite_failure", {}),
    ):
        with monkeypatch.context() as change:
            change.setitem(row, field, value)
            with pytest.raises(ValueError, match=_INVALID):
                _rebuild(archive, archive.edits)
    archive.rights.side_effect = ValueError("SOURCE_BOUND_REWRITE_SOURCE_UNAVAILABLE")
    with pytest.raises(ValueError, match=_INVALID):
        _rebuild(archive, archive.edits)


@pytest.mark.parametrize("change", [
    lambda source, rows: rows.pop(),
    lambda source, rows: rows.append(rows[-1]),
    lambda source, rows: rows.reverse(),
    lambda source, rows: rows[0].update(text=_SOURCE),
    lambda source, rows: rows[4].update(path=_MIDDLE),
    lambda source, rows: rows[2].update(block_id=_BROKEN),
    lambda source, rows: rows[3].update(block_id=_OWNER),
    lambda source, rows: rows[3].update(block_id=_BROKEN.replace("0000", "0001")),
    lambda source, rows: rows[3].update(block_id=_OWNER.replace("4cde", "4cdd")),
    lambda source, rows: rows[3].update(block_id=_OWNER.replace("-4cde-8f01", "")),
    lambda source, rows: rows[3].update(block_id=None),
    lambda source, rows: rows[3].update(action="retain"),
    lambda source, rows: rows[4].update(action="retain"),
    lambda source, rows: rows[4].update(extra="unsupported"),
    lambda source, rows: rows[5].update(action="rewrite"),
    lambda source, rows: rows[6].update(text="Inspect the hose for 12 cracks."),
    lambda source, rows: source["blocks"][2].update(type="ordered_list"),
    lambda source, rows: source["blocks"][2]["items"].append(_EXTRA_SOURCE),
    lambda source, rows: source["blocks"][2].update(items=[_TORQUE, *_REAR]),
])
def test_misaligned_rows_or_unsupported_failures_are_rejected(change):
    source, raw, _ = _fixture()
    change(source, raw["replacements"])
    with pytest.raises(ValueError, match=_INVALID):
        repair._restore_rollout_list_id(source, raw, prompt_version=auto._NOTE_LABEL_PROMPT_VERSION)


def test_single_omission_can_span_the_separator_between_uuid_groups():
    source, raw, _ = _fixture()
    received = _OWNER[:15] + _OWNER[20:]
    raw["replacements"][3]["block_id"] = received
    draft, rejected, receipt = repair._restore_rollout_list_id(
        source, raw, prompt_version=auto._NOTE_LABEL_PROMPT_VERSION,
    )
    assert _MIDDLE in rejected and receipt["received_block_id"] == received
    assert draft["replacements"][3]["block_id"] == _OWNER
    assert raw["replacements"][3]["block_id"] == received
    for start in (3, 21, 31):
        assert not repair._unique_list_id(source, _OWNER[:start] + _OWNER[start + 5:], _OWNER)


def test_no_implicit_label_restoration_or_damaged_edge_item():
    source, raw, _ = _fixture()
    rows = raw["replacements"]
    rows[3]["block_id"] = _OWNER
    rows[2]["block_id"] = _BROKEN
    with pytest.raises(ValueError, match=_INVALID):
        repair._restore_rollout_list_id(source, raw, prompt_version=auto._NOTE_LABEL_PROMPT_VERSION)
    rows[2]["block_id"] = _OWNER
    rows[3]["block_id"] = _BROKEN
    source["blocks"][4]["text"] = "Note: " + _HOSE
    with pytest.raises(ValueError, match=_INVALID):
        repair._restore_rollout_list_id(source, raw, prompt_version=auto._NOTE_LABEL_PROMPT_VERSION)


def test_ambiguous_omission_and_wrong_guard_are_rejected():
    source, raw, _ = _fixture()
    with pytest.raises(ValueError, match=_INVALID):
        repair._restore_rollout_list_id(source, raw, prompt_version=auto._PROSE_PROMPT_VERSION)
    for other in (_BROKEN, _OWNER.replace("-4cde", "-4cdd")):
        source["blocks"][0]["block_id"] = other
        raw["replacements"][0]["block_id"] = other
        with pytest.raises(ValueError, match=_INVALID):
            repair._restore_rollout_list_id(source, raw, prompt_version=auto._NOTE_LABEL_PROMPT_VERSION)
    repeated = _OWNER.replace("-4cde", "-89ab")
    assert not repair._unique_list_id({"blocks": [{"block_id": repeated}]}, _BROKEN, repeated)
