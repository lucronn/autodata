"""Synthetic variants of complete prescriptions and archived partial replies."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from autodata_ingestion import held_draft, procedure_rewrite as rewrite, procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import SOURCE_BOUND_CORRECTION_PROFILE
from autodata_ingestion.workshop_quality import fixed_wording_below_minimum, require_workshop_revision
from test_procedure_rewrite_full import document, Draft


def filter_document():
    source = document(
        "Synthetic service",
        "Remove the old oil filter by turning it counterclockwise. "
        "Clean gasket seal area on engine oil filter mounting surface. "
        "If the engine is equipped with an adapter base, ensure that the threaded nipple or bolt is properly tightened. "
        "Lightly oil the gasket with clean engine oil and install the filter. "
        "After oil filter gasket contacts oil filter mounting surface, tighten the filter an additional 3/4 to 1 full turn. "
        "When necessary, use a cap-type wrench or a strap-type wrench with a swivel handle to ensure proper installation. "
        "With the engine oil level at the proper level, run the engine for 3 minutes and thoroughly check the filter area for leaks."
    )
    source["blocks"][0].update(type="heading", level=2)
    return source


def lin_document(*extra):
    actor, target, network = "the master controller", "the smart device", "the LIN bus"
    return document(
        f"Usually, when you switch on the ignition, {actor} will wake up {target}s over {network}. "
        f"If {target} does not wake up, {actor} will set a DTC for that device "
        f"and will continue to try to wake up {target}. "
        f"This can be seen by the toggling voltage on {network}.",
        *extra,
    )


def _reply(slot):
    return {
        "introduction": "This article covers workshop service.",
        "replacements": [held_draft._row(slot, slot["required_text"])],
    }


@pytest.mark.parametrize("profile", (auto.PROFILE, auto.SOURCE_BOUND_REWRITE_PROFILE, auto.PUBLISHED_REWRITE_PROFILE))
@pytest.mark.parametrize("example,prior_guard", (
    (filter_document, auto._FILTER_PREPARATION_PROMPT_VERSION),
    (lin_document, auto._OPTIONAL_OBSERVATION_PROMPT_VERSION),
))
def test_full_passages_replay_distinct_wording_under_the_bound_guard(example, prior_guard, profile):
    source = example()
    guided = profile != auto.PUBLISHED_REWRITE_PROFILE
    context = {} if guided else {"link_labels": {}}
    archived = auto._workshop_prompt(
        auto._base_auto_prompt(source, context=context, profile_version=profile, include_unique_tokens=True),
        component_actions=True, phrase_guidance=guided, diagnostic_source=source if guided else None,
        coolant_conditions=True,
    )
    current = rewrite.build_rewrite_prompt(source, context=context, profile_version=profile)
    previous, successor = json.loads(archived), json.loads(current)
    assert previous["prompt_version"] == prior_guard
    old, = previous["slots"]
    new, = successor["slots"]
    version, changes = auto.complete_passage_recasts(source, prior_guard)
    assert version == successor["prompt_version"] == prior_guard + "-passages-v1"
    assert changes == {old["path"]: (old["required_text"], new["required_text"])}
    assert new == {**old, "required_text": changes[old["path"]][1]}
    assert fixed_wording_below_minimum(source, previous["slots"], {})
    assert not fixed_wording_below_minimum(source, successor["slots"], {})

    for prompt, guard, slot, wrong in ((archived, prior_guard, old, new), (current, version, new, old)):
        assert auto._auto_prompt_version(
            source, context=context, profile_version=profile, prompt_hash=sha256(prompt.encode()).hexdigest(),
        ) == guard
        reply = _reply(slot)
        candidate = auto.render_auto(source, reply, prompt_version=guard, profile_version=profile)
        validation = auto.validate_auto(source, candidate, response=reply, prompt_version=guard, profile_version=profile)
        assert validation.passed
        assert validation.report["validator_version"].endswith("-passages-v1") == (guard == version)
        auto.require_current_publication_checks(source, candidate, saved_prompt_version=guard)
        with pytest.raises(ValueError, match="MUTATION"):
            auto.render_auto(source, _reply(wrong), prompt_version=guard, profile_version=profile)

    result = rewrite.rewrite_ordered_document(source, client=Draft(_reply(new)), context=context, profile_version=profile)
    assert result.error_code is None
    score = require_workshop_revision(source, result.document, "synthetic")
    assert score["new_phrases"] * 100 >= 90 * score["phrases"]


@pytest.mark.parametrize("example,original,changed", (
    (filter_document, "counterclockwise", "clockwise"),
    (filter_document, "gasket seal area", "cover surface"),
    (filter_document, "adapter base", "heater base"),
    (filter_document, "threaded nipple or bolt", "threaded nipple and bolt"),
    (filter_document, "clean engine oil", "used engine oil"),
    (filter_document, "3/4 to 1", "1/4 to 1"),
    (filter_document, "After oil", "Before oil"),
    (filter_document, "strap-type", "chain-type"),
    (filter_document, "When necessary", "Always"),
    (filter_document, "3 minutes", "8 minutes"),
    (filter_document, "for leaks.", "for leaks. Disconnect the switch."),
    (lin_document, "Usually", "Always"),
    (lin_document, "switch on", "switch off"),
    (lin_document, "does not wake", "does wake"),
    (lin_document, "master controller", "other controller"),
    (lin_document, "a DTC", "two DTCs"),
    (lin_document, "will continue", "will cease"),
    (lin_document, "toggling voltage", "supply voltage"),
    (lin_document, "LIN bus", "CAN bus"),
))
def test_altered_facts_cannot_reuse_a_prescription(example, original, changed):
    source = example()
    prior = auto._auto_prompt_payload_v69(source, context={})["prompt_version"]
    guard, changes = auto.complete_passage_recasts(source, prior)
    assert changes
    slot = source["blocks"][-1]
    assert original in slot["text"]
    slot["text"] = slot["text"].replace(original, changed)
    assert auto.complete_passage_recasts(source, prior) == (prior, {})
    assert not held_draft._plan(source)["prompt_version"].endswith("-passages-v1")
    with pytest.raises(ValueError, match="REWRITE_PRESCRIPTION_MUTATION"):
        auto._passage_guard(source, guard)


@pytest.mark.parametrize("example,wrong_guard,original,changed", (
    (filter_document, auto._OPTIONAL_OBSERVATION_PROMPT_VERSION, "counterclockwise", "clockwise"),
    (lin_document, auto._FILTER_PREPARATION_PROMPT_VERSION, "keeps trying", "stops trying"),
))
def test_reject_wrong_guard_and_changed_successor(example, wrong_guard, original, changed):
    source = example()
    assert auto.complete_passage_recasts(source, wrong_guard) == (wrong_guard, {})
    plan = held_draft._plan(source)
    guard = plan["prompt_version"]
    profile = auto.PROFILE if example == filter_document else SOURCE_BOUND_CORRECTION_PROFILE
    slot, = plan["slots"]
    reply = _reply(slot)
    candidate = auto.render_auto(source, reply, prompt_version=guard, profile_version=profile)
    before = deepcopy(candidate)
    candidate["blocks"][-1]["text"] = candidate["blocks"][-1]["text"].replace(original, changed)
    assert candidate != before
    with pytest.raises(ValueError, match="REWRITE_PRESCRIPTION_MUTATION"):
        auto.require_current_publication_checks(source, candidate, saved_prompt_version=guard)
    reply["replacements"][0]["text"] = candidate["blocks"][-1]["text"]
    assert auto.failed_rewrite_passages(source, reply, prompt_version=guard) == [
        {"path": slot["path"], "code": "REWRITE_PRESCRIPTION_MUTATION"},
    ]


@pytest.mark.parametrize("complete", (False, True))
def test_ordinal_and_patch_replay_preserve_both_component_and_passage_bindings(complete):
    source = lin_document("Remove the bolts and the oil pump screen and pickup tube.", "Inspect the seal for cracks.")
    prompt = held_draft.build_held_prompt(source, complete_passages=complete)
    guard = json.loads(prompt)["prompt_version"]
    assert guard == "full-prose-auto-prompt-v76" + ("-passages-v1" if complete else "")
    assert auto._auto_prompt_version(
        source, context={}, profile_version=auto.HELD_REWRITE_PROFILE, prompt_hash=sha256(prompt.encode()).hexdigest(),
    ) == guard
    raw = {
        "introduction": "This article covers workshop service.",
        "rewrites": [{"slot": 1, "candidates": ["Check for cracks in the seal."] * 3}],
    }
    draft = held_draft.resolve_held_draft(source, raw, prompt_version=guard)
    assert held_draft._plan(source, draft=draft)["prompt_version"] == guard
    candidate = auto.render_auto(source, raw, prompt_version=guard, profile_version=auto.HELD_REWRITE_PROFILE)
    auto.require_current_publication_checks(source, candidate, saved_prompt_version=guard)
    assert draft["replacements"][0]["text"].startswith("Typically," if complete else "Usually,")
