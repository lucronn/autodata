"""Manual review of v55 terminal numbers with an absorbed preposition."""

from copy import deepcopy

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto, procedure_rewrite_full as full
from autodata_ingestion import retained_held_patch as repair
from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
from test_held_rewrite import _PUBLISHED, _REPLACEMENT, _SOURCE
from test_held_scope_repair import _OMITTED, _PRIOR, _REFERRAL
from test_held_wording_repair import _COVER, _edit, _INSTALL
from test_rollout_wording_repair import _failed_archive


_TECHNICAL = "REWRITE_TECHNICAL_MUTATION"
_INVALID = "^HELD_PATCH_RECOVERY_INVALID$"
_SIMILAR = "Remove the cover from the pump carefully."
_CHECK = "Check for continuity between terminal 28 & Ground."
_DRAFT = "Check continuity from terminal 28 to ground."
_REVIEWED = "Check continuity from ground to terminal 28."
_TERMINAL = "/blocks/3/text"
_SCOPE = "/blocks/4/text"


def test_each_difference_must_be_bound_to_the_same_numbered_terminal():
    original = "Compare terminal 28, terminal 34 & Ground. Use 14 volts."
    proposed = "Compare terminal 28 of connector A and terminal 34 at ground. Use 14 volts."
    assert repair._terminal_prepositions_only(original, proposed)
    assert not repair._terminal_prepositions_only(original, original)
    assert not repair._terminal_prepositions_only(proposed, original)
    for changed in (
        proposed.replace("34 at", "34 from"), proposed.replace("28 of", "28 To"),
        proposed.replace("28 of", "28  of"), proposed.replace("28 of", "28 volts"),
        proposed.replace("28 of", "38 of"), proposed.replace("14 volts", "14 amps"),
        proposed.replace("terminal 34", "nonterminal 34"), proposed + " Measure 14 volts.",
        proposed.replace(" Use 14 volts.", ""),
    ):
        assert not repair._terminal_prepositions_only(original, changed)
    assert not repair._terminal_prepositions_only(original.replace("terminal 28", "pin 28"), proposed)
    assert not repair._terminal_prepositions_only("Check terminal 28.5.", "Check terminal 28.5 to ground.")
    assert not repair._terminal_prepositions_only("Check terminal 28 of A.", "Check terminal 28 at A.")
    assert not repair._terminal_prepositions_only(
        "Check terminal 28, then pin 28.", "Check terminal 28, then pin 28 to ground.",
    )
    assert not repair._terminal_prepositions_only(
        "Check terminal 28, 14 volts, 2 amps.", "Check terminal 28 at ground, 2 amps, 14 volts.",
    )


@pytest.mark.parametrize("cover", [_SIMILAR, _SOURCE[:-1]])
def test_terminal_review_replays_original_failures_and_requires_all_edits(monkeypatch, cover):
    archive = _failed_archive(monkeypatch, cover, _TECHNICAL, extra={_CHECK: _DRAFT, _REFERRAL: _OMITTED})
    [attempt] = archive.rounds
    saved = deepcopy(attempt)
    edits = {
        _COVER: _edit(_SOURCE, cover, _REPLACEMENT), _TERMINAL: _edit(_CHECK, _DRAFT, _REVIEWED),
        _SCOPE: _edit(_REFERRAL, _OMITTED, _PRIOR),
    }

    def rebuild(changes, *, lock=False):
        return repair._rebuild(archive.cur, archive.article, archive.prior, lock=lock, wording_edits=changes)

    plan = rebuild(edits)
    assert rebuild(edits, lock=True).evidence == plan.evidence
    assert plan.validation.passed and attempt == saved
    assert plan.evidence["guard_version"] == auto._PROSE_PROMPT_VERSION
    assert plan.evidence["prior_error_code"] == _TECHNICAL and plan.evidence["new_model_dispatches"] == 0
    assert plan.evidence["prior_draft_hash"] == saved["response_hash"]
    assert plan.evidence["rejected_paths"] == [_COVER, _TERMINAL]
    assert plan.evidence["scope_rejected_paths"] == [_SCOPE]
    assert plan.evidence["paths"] == list(edits)
    assert plan.reply["replacements"][3] == {**saved["response"]["replacements"][3], "text": _REVIEWED}
    assert full._technical_tokens(_REVIEWED) == full._technical_tokens(_CHECK) == ("28",)
    assert full._technical_tokens(_DRAFT) == ("28 to",)
    with pytest.raises(ValueError, match=_TECHNICAL):
        auto.render_auto(plan.source, attempt["response"], prompt_version=auto._PROSE_PROMPT_VERSION)
    with pytest.raises(ValueError, match=_INVALID):
        repair._failed_rollout_paths(plan.source, attempt["response"], prompt_version=auto._NOTE_LABEL_PROMPT_VERSION,
                                     error_code=_TECHNICAL)
    for path in edits:
        with pytest.raises(ValueError, match=_INVALID):
            rebuild({key: edit for key, edit in edits.items() if key != path})
    for field in ("source_sha256", "prior_sha256"):
        with pytest.raises(ValueError, match=_INVALID):
            rebuild({**edits, _TERMINAL: {**edits[_TERMINAL], field: "0" * 64}})
    for unsafe in ("Check continuity at terminal 28 to ground.", "Check ground continuity at terminal 29."):
        with pytest.raises(ValueError, match=_TECHNICAL):
            rebuild({**edits, _TERMINAL: _edit(_CHECK, _DRAFT, unsafe)})
    with pytest.raises(QualityHold, match=WORDING_LOW):
        rebuild({**edits, _COVER: _edit(_SOURCE, cover, _PUBLISHED)})

    evidence = deepcopy(plan.evidence)
    monkeypatch.setattr(repair, "_archived_held_parent", lambda *args, **kwargs: (archive.prior, evidence))
    job = {"request_generation": 1, "transformation_key": plan.key,
           "source_revision_id": archive.prior["source_revision_id"],
           "canonical_article_id": archive.prior["canonical_article_id"]}
    candidate = {"normalized_source_document": plan.source, "canonical_document": plan.document}
    args = archive.cur, job, archive.article, candidate
    assert repair.resolve_held_patch_recovery(*args).reply == plan.reply
    evidence["rejected_paths"].remove(_TERMINAL)
    with pytest.raises(ValueError, match=_INVALID):
        repair.resolve_held_patch_recovery(*args)


@pytest.mark.parametrize("extra", [
    {"Check terminal 31.": "Check terminal 38."},
    {_INSTALL: "Take the filter out of the pump."},
])
def test_terminal_review_rejects_another_technical_or_action_change(monkeypatch, extra):
    archive = _failed_archive(monkeypatch, _SIMILAR, _TECHNICAL, extra={_CHECK: _DRAFT, **extra})
    with pytest.raises(ValueError, match=_INVALID):
        repair._failed_rollout_paths(archive.candidate["normalized_source_document"], archive.rounds[0]["response"],
                                     prompt_version=auto._PROSE_PROMPT_VERSION, error_code=_TECHNICAL)


def test_terminal_difference_cannot_be_a_companion_to_an_existing_rollout_error(monkeypatch):
    archive = _failed_archive(monkeypatch, _SOURCE, "REWRITE_UNCHANGED", extra={_CHECK: _DRAFT})
    with pytest.raises(ValueError, match=_INVALID):
        repair._failed_rollout_paths(archive.candidate["normalized_source_document"], archive.rounds[0]["response"],
                                     prompt_version=auto._PROSE_PROMPT_VERSION, error_code="REWRITE_UNCHANGED")
