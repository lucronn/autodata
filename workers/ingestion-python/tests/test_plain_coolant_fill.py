"""A cold-system fill keeps the specified coolant, vessel and fill line through replay."""

from hashlib import sha256
import json

import pytest

from autodata_ingestion import held_draft, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, HELD_PATCH_PROFILE, HELD_REWRITE_PROFILE, PUBLISHED_REWRITE_PROFILE,
    SOURCE_BOUND_REWRITE_PROFILE, digest_json,
)
from autodata_ingestion.authored_procedure_scope import require_authored_passage_scope
from autodata_ingestion.procedure_rewrite_full import render_full
from test_complete_service_passages import lin_document
from test_procedure_rewrite_full import Draft, document, response


_CONDITION = "With a cold system, "
_ACTION = "add coolant "
_LINE = "to the fill line on the radiator surge tank."
_MARK = "to reach the fill mark in the radiator’s surge tank."
_SOURCE = _CONDITION + _ACTION + _LINE
_REWORDING = _CONDITION + _ACTION + _MARK
_MIXTURE = _CONDITION + "add the coolant mixture " + _LINE
_NOTE = "Note: Check for cracks in the seal."
_INTRO = "This procedure describes coolant service."
_GUARD = "full-prose-auto-prompt-v61-coolant-v1"


def _source():
    return document("Note: Inspect the seal for cracks.", _SOURCE)


@pytest.mark.parametrize("profile,archived_hash,report_hash", [
    (AUTOMATIC_REWRITE_PROFILE, "10aaf1ca41ca5709a8a48e94d63f6046ed824a9d04ece8e0cc0c5fd05b92db6f",
     "2966e779c3f432c604c5273d5cfa08dd960dc331fd21c3a028680b77ee3f0915"),
    (SOURCE_BOUND_REWRITE_PROFILE, "3c4b87025ee1c51f44345f2eba460909cc9eddc4f8728756d42bfbc26c5e9fb9",
     "f2584e3714d1c1a1175b11683fa98f2a33aa7e5e68d32018792a29a6d52331eb"),
    (PUBLISHED_REWRITE_PROFILE, "6581f860bb38943f1d9780a56b5dc1da16dae3652ce4f4aa340eb73ae092956c",
     "85aae858e8c89854cfb146bc2462891a28c50bd5d634f7eafed13ba805d13e6e"),
])
def test_current_fill_rewrites_and_historical_retention_replay(profile, archived_hash, report_hash):
    source = _source()
    context = {"link_labels": {}} if profile == PUBLISHED_REWRITE_PROFILE else {}
    prompt = rewrite.build_rewrite_prompt(source, context=context, profile_version=profile)
    assert json.loads(prompt)["slots"][-1]["required_action"] == "rewrite"
    reply = response(_NOTE, _REWORDING, introduction=_INTRO)
    result = rewrite.rewrite_ordered_document(source, client=Draft(reply), context=context, profile_version=profile)
    assert result.error_code is None
    assert result.prompt_hash != archived_hash
    for prompt_hash in (result.prompt_hash, archived_hash):
        assert auto._auto_prompt_version(
            source, context=context, profile_version=profile, prompt_hash=prompt_hash,
        ) == _GUARD
    auto.require_current_publication_checks(source, result.document, saved_prompt_version=_GUARD)
    require_authored_passage_scope(_SOURCE, _REWORDING)

    prior = response(_NOTE, _SOURCE, introduction=_INTRO)
    prior["replacements"][-1].update(action="retain", reason="Preserve the fill instruction.")
    old = auto.render_auto(source, prior, prompt_version=_GUARD, profile_version=profile)
    report = auto.validate_auto(source, old, response=prior, prompt_version=_GUARD, profile_version=profile)
    assert report.passed and digest_json(report.report) == report_hash
    auto.require_current_publication_checks(source, old, saved_prompt_version=_GUARD)


def test_held_ordinals_keep_their_prompt_and_select_only_the_proved_action():
    source = _source()
    raw = {"introduction": _INTRO, "rewrites": [
        {"slot": 1, "candidates": [_NOTE] * 3},
        {"slot": 2, "candidates": [_MIXTURE, _REWORDING.replace("cold", "hot"), _REWORDING]},
    ]}
    result = rewrite.rewrite_ordered_document(source, client=Draft(raw), context={}, profile_version=HELD_REWRITE_PROFILE)
    assert result.prompt_hash == "4a70c4b75cd6be3d195be3153dce6da663a5b0e9fc9b9726e212656fcba0e40f"
    assert result.error_code is None and result.document["blocks"][-1]["text"] == _REWORDING
    auto.require_current_publication_checks(source, result.document, saved_prompt_version=_GUARD)


@pytest.mark.parametrize("apostrophe", ["’", "'"])
def test_v61_held_patch_preserves_the_complete_fill(apostrophe):
    source = _source()
    draft = response(_NOTE, _SOURCE, introduction=_INTRO)
    patch = {"draft": draft, "targets": ["/blocks/1/text"]}
    prompt = rewrite.build_rewrite_prompt(source, context=patch, profile_version=HELD_PATCH_PROFILE)
    version = json.loads(prompt)["prompt_version"]
    assert version == "full-prose-auto-prompt-v61"
    wording = _REWORDING.replace("’", apostrophe)
    raw = {"rewrites": [{"slot": 1, "candidates": [wording] * 3}]}
    saved = held_draft.resolve_patch(source, raw, patch)
    options = {"prompt_version": version, "profile_version": HELD_PATCH_PROFILE}
    candidate = auto.render_auto(source, saved, **options)
    assert auto.validate_auto(source, candidate, response=saved, **options).passed
    assert candidate["blocks"][-1]["text"] == wording
    auto.require_current_publication_checks(source, candidate, saved_prompt_version=version)
    require_authored_passage_scope(_SOURCE, wording)


@pytest.mark.parametrize("change", [
    _MIXTURE, _ACTION.capitalize() + _MARK, _CONDITION + "add coolant.",
    _REWORDING.replace("cold", "warm"), _REWORDING.replace("system", "engine"),
    _REWORDING.replace("add coolant", "add water"), _REWORDING.replace("add", "remove"),
    _REWORDING.replace("reach", "exceed"), _REWORDING.replace("fill mark", "minimum mark"),
    _REWORDING.replace("radiator’s surge tank", "expansion tank"),
    _REWORDING.replace("radiator’s surge tank", "radiator"),
    _REWORDING.replace("surge tank.", "surge tank and close the valve."),
])
def test_changed_operation_cannot_pass_the_current_or_archived_publication_checks(change):
    source = _source()
    reply = response(_NOTE, change, introduction=_INTRO)
    with pytest.raises(ValueError, match="REWRITE_QUALIFIER_MUTATION"):
        auto.render_auto(source, reply, prompt_version=_GUARD)
    with pytest.raises(ValueError, match="REWRITE_QUALIFIER_MUTATION"):
        require_authored_passage_scope(_SOURCE, change)
    candidate = render_full(source, reply, profile_version=HELD_PATCH_PROFILE)
    with pytest.raises(ValueError, match="REWRITE_QUALIFIER_MUTATION"):
        auto.require_current_publication_checks(source, candidate, saved_prompt_version="full-prose-auto-prompt-v61")


def test_mixture_and_plain_coolant_do_not_share_a_fill_operation():
    assert auto._cold_coolant_condition(_MIXTURE) != auto._cold_coolant_condition(_SOURCE)
    with pytest.raises(ValueError, match="REWRITE_QUALIFIER_MUTATION"):
        auto.require_coolant_condition(_MIXTURE, _REWORDING)


@pytest.mark.parametrize("complete", [False, True])
def test_retained_fill_replays_on_either_side_of_the_complete_passage_change(complete):
    source = lin_document(_SOURCE)
    base = auto._base_auto_prompt(source, context={}, profile_version=auto.PROFILE, include_unique_tokens=True)
    archived = auto._workshop_prompt(
        base, component_actions=True, phrase_guidance=True, diagnostic_source=source,
        coolant_conditions=True, retain_plain_fill=True, complete_passages=complete,
    )
    assert json.loads(archived)["slots"][-1]["required_action"] == "retain"
    assert auto._auto_prompt_version(
        source, context={}, prompt_hash=sha256(archived.encode()).hexdigest(),
    ) == json.loads(archived)["prompt_version"]
