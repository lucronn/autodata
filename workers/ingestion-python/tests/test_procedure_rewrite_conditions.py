"""Protect explicit Workshop procedure conditions and applicability."""

from hashlib import sha256
import json

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion.article_lifecycle_types import (
    HELD_REWRITE_PROFILE, PUBLISHED_REWRITE_PROFILE, SOURCE_BOUND_REWRITE_PROFILE, digest_json,
)
from autodata_ingestion.authored_procedure_scope import require_authored_passage_scope
from autodata_ingestion.procedure_rewrite import build_rewrite_prompt, rewrite_ordered_document
from autodata_ingestion.procedure_rewrite_full import render_full
from test_procedure_rewrite_auto import PROFILE, _scoped_prose_response, _scoped_prose_source, run
from test_procedure_rewrite_full import Draft, document


RESERVOIR = "Open the coolant reservoir when the engine has cooled."
EARLY_RESERVOIR = "Open the coolant reservoir before the engine cools down."
HIGH_VOLTAGE = "Disconnect the battery cable before working on the high-voltage connector."
OPTION = "On vehicles with air suspension, remove the shield."
OPTION_HEADING = "Vehicles with air suspension: Remove the shield."
OPTION_CONDITION = "Remove the shield when the vehicle has air suspension."
PLACEMENTS = pytest.mark.parametrize("in_cell", [False, True], ids=["article", "table-cell"])


@PLACEMENTS
@pytest.mark.parametrize("original,draft", [
    (RESERVOIR, EARLY_RESERVOIR),
    ("Open the bleed valve when the system is cool.", "Open the bleed valve before the system cools down."),
    (HIGH_VOLTAGE, "Detach the battery cable after carrying out work on the high-voltage connector."),
    (HIGH_VOLTAGE, "Detach the battery cable before working on the high-voltage battery."),
    ("Disconnect the connector after the indicator lamp goes out.",
     "Detach the connector before the indicator lamp goes out."),
    ("Open the coolant reservoir with the engine cold.", "Open the coolant reservoir with the engine hot."),
    ("Open the coolant reservoir with the engine cold.",
     "Open the coolant reservoir with the engine at operating temperature."),
    ("With the engine cold, open the coolant reservoir.", "With the engine hot, open the coolant reservoir."),
    ("Open the coolant reservoir as long as the engine is cool.",
     "Open the coolant reservoir as long as the engine is hot."),
    ("Open the coolant reservoir provided the engine is cool.",
     "Open the coolant reservoir provided that the engine is hot."),
    (OPTION, "Take the shield off on all vehicles."),
    (OPTION, "Take the shield off on vehicles with coil springs."),
    (OPTION, "Take the shield off."),
    ("Remove the shield.", "Take the shield off on vehicles with air suspension."),
    (OPTION_HEADING, "Take the shield off."),
    (OPTION_HEADING, "Vehicles with coil springs: Take the shield off."),
    (OPTION_CONDITION, "Take the shield off."),
    (OPTION_CONDITION, "Take the shield off when the vehicle has coil springs."),
    ("Remove the shield.", "If the vehicle has air suspension, take the shield off."),
])
def test_rejects_changed_conditions_and_vehicle_scope(in_cell, original, draft):
    source = _scoped_prose_source(original, in_cell=in_cell)
    prompt = auto.build_auto_prompt(source, context={})
    payload = _scoped_prose_response(prompt, draft)
    result = run(source, payload)
    assert result.error_code == "REWRITE_QUALIFIER_MUTATION"
    assert result.document == source
    candidate = render_full(source, payload, profile_version=PROFILE, include_cell_blocks=in_cell)
    version = json.loads(prompt)["prompt_version"]
    checked = auto.validate_auto(source, candidate, response=payload, prompt_version=version)
    assert checked.error_codes == ("REWRITE_QUALIFIER_MUTATION",)


@PLACEMENTS
@pytest.mark.parametrize("original,draft", [
    (RESERVOIR, "When the engine has cooled, open the coolant reservoir."),
    ("Open the coolant reservoir after the engine has cooled.",
     "Once the engine has cooled, open the coolant reservoir."),
    (HIGH_VOLTAGE, "Before working on the high-voltage connector, detach the battery cable."),
    (OPTION, "Take the shield off on vehicles equipped with air suspension."),
    (OPTION_HEADING, "Take the shield off on vehicles with air suspension."),
    ("For models equipped with a trailer package, inspect the connector.",
     "Check the connector on models with a trailer package."),
    ("Inspect the shield on vehicle body panels for wear.",
     "Check the shield on vehicle body panels for signs of wear."),
    ("Remove the shield when the vehicle has stopped.",
     "Take the shield off when the vehicle has stopped."),
    ("When the vehicle has cooled, inspect the seal.",
     "Check the seal when the vehicle has cooled."),
    ("Open the coolant reservoir with the engine cold.",
     "With the engine cold, open the coolant reservoir."),
    ("Open the coolant reservoir as long as the engine is cool.",
     "As long as the engine is cool, open the coolant reservoir."),
    ("Open the coolant reservoir provided the engine is cool.",
     "Provided that the engine is cool, open the coolant reservoir."),
    ("Remove the radiator cover with a screwdriver.", "With a screwdriver, take the radiator cover off."),
])
def test_proven_conditions_still_support_distinct_prose(in_cell, original, draft):
    source = _scoped_prose_source(original, in_cell=in_cell)
    prompt = auto.build_auto_prompt(source, context={})
    assert json.loads(prompt)["slots"][-1]["required_action"] == "rewrite"
    response = _scoped_prose_response(prompt, draft)
    result = run(source, response)
    assert result.error_code is None
    verified = auto.validate_auto(source, result.document, response=response)
    assert verified.passed
    assert verified.report["changed_prose_slots"] == [row["path"] for row in response["replacements"]]


@PLACEMENTS
@pytest.mark.parametrize("original,draft", [
    ("Open the coolant reservoir after the engine has cooled and the fan has stopped.", EARLY_RESERVOIR),
    ("The shield can be removed on vehicles with air suspension.", "Take the shield off on all vehicles."),
    (OPTION_CONDITION, "Take the shield off."),
])
def test_retains_conditions_without_a_proven_binding(in_cell, original, draft):
    source = _scoped_prose_source(original, in_cell=in_cell)
    prompt = auto.build_auto_prompt(source, context={})
    assert json.loads(prompt)["slots"][-1]["required_action"] == "retain"
    response = _scoped_prose_response(prompt, draft)
    rejected = run(source, response)
    assert rejected.error_code == "REWRITE_QUALIFIER_MUTATION"
    assert rejected.document == source
    response["replacements"][-1].update(action="retain", text=original, reason="Exact service condition.")
    retained = run(source, response)
    assert retained.error_code is None
    checked = auto.validate_auto(source, retained.document, response=response)
    assert checked.report["changed_prose_slots"] == ["/blocks/0/text"]
    assert checked.report["retained_paths"] == [response["replacements"][-1]["path"]]


@pytest.mark.parametrize("introduction", [
    "Component access on all vehicles.",
    "Coolant access before the engine cools down.",
])
def test_procedure_conditions_cannot_be_added_in_the_introduction(introduction):
    source = _scoped_prose_source("Remove the shield.", in_cell=False)
    prompt = auto.build_auto_prompt(source, context={})
    response = _scoped_prose_response(prompt, "Take the shield off.")
    response["introduction"] = introduction
    assert run(source, response).error_code == "REWRITE_INTRODUCTION_UNSUPPORTED_CLAIM"


@pytest.mark.parametrize("in_cell,prompt_hash,candidate_hash,report_hash", [
    (False, "52c6e99085eea24b0280f04766bca404f185a53e60569302ab31279ee2e8d8f3",
     "e3b122970cdcbf182aa24a557fa6ff7bca7bc7b099b67919826c601568853c02",
     "5a0dc4f4a94015ddaffd755f7f8cf814d62af72636b7f2cd59e2c3cffe6b422d"),
    (True, "47deaec3c6f3e978d83303b2934bc2ea71e1ea790e2d6c9d0a8c7dc05c15a9b9",
     "b3368c6a16a6970429ef8ae4af25f10423ca0a0a106f006079186b3b9e9d234d",
     "405eaa26686ceaca48f987496523d38f05ec80f598270e2009e2725faec425b1"),
])
def test_v51_replay_preserves_saved_prompt_document_and_validation(in_cell, prompt_hash, candidate_hash, report_hash):
    source = _scoped_prose_source(RESERVOIR, in_cell=in_cell)
    context = {"make": "Fixture"}
    prompt = auto._build_auto_prompt_v51(source, context=context)
    assert sha256(prompt.encode()).hexdigest() == prompt_hash
    version = auto._auto_prompt_version(source, context=context, prompt_hash=prompt_hash)
    assert version == "full-prose-auto-prompt-v51"
    payload = _scoped_prose_response(prompt, EARLY_RESERVOIR)
    candidate = auto.render_auto(source, payload, prompt_version=version)
    historical = auto.validate_auto(source, candidate, response=payload, prompt_version=version)
    assert historical.passed
    assert digest_json(candidate) == candidate_hash
    assert digest_json(historical.report) == report_hash
    current = auto.validate_auto(source, candidate, response=payload)
    assert current.error_codes == ("REWRITE_QUALIFIER_MUTATION",)
    assert current.report["validator_version"] == "full-prose-auto-validator-v53"


COLD_RESERVOIR = "With a cold system, open the coolant reservoir."
COLD_FILL = "With a cold system, add the coolant mixture to the fill line on the radiator surge tank."
REWRITTEN_FILL = (
    "When the system is cold, add enough coolant mixture to bring the level in the radiator surge tank "
    "up to its fill line."
)


@PLACEMENTS
@pytest.mark.parametrize("profile", [PROFILE, SOURCE_BOUND_REWRITE_PROFILE, PUBLISHED_REWRITE_PROFILE])
@pytest.mark.parametrize("original,draft", [
    (COLD_RESERVOIR, "Open the coolant reservoir when the system is cold."),
    ("Open the coolant reservoir when the system is cold.", COLD_RESERVOIR),
    ("With a cold engine, open the radiator cap.", "Open the radiator cap when the engine is cold."),
    (COLD_FILL, REWRITTEN_FILL),
    (COLD_FILL, "Add to the fill line on the radiator surge tank the coolant mixture when the system is cold."),
    (REWRITTEN_FILL, COLD_FILL),
])
def test_cold_prerequisite_survives_current_drafting_and_publication(in_cell, profile, original, draft):
    source = _scoped_prose_source(original, in_cell=in_cell)
    prompt = build_rewrite_prompt(source, context={}, profile_version=profile)
    assert json.loads(prompt)["slots"][-1]["required_action"] == "rewrite"
    response = _scoped_prose_response(prompt, draft)
    result = rewrite_ordered_document(source, client=Draft(response), context={}, profile_version=profile)
    assert result.error_code is None
    version = auto._auto_prompt_version(source, context={}, prompt_hash=result.prompt_hash, profile_version=profile)
    assert version == result.model_metadata["prompt_version"] == "full-prose-auto-prompt-v55-coolant-v1"
    validation = auto.validate_auto(
        source, result.document, response=response, prompt_version=version, profile_version=profile,
    )
    assert validation.passed
    assert validation.report["validator_version"] == "full-prose-auto-validator-v53-coolant-v1"
    auto.require_current_publication_checks(source, result.document, saved_prompt_version=version)
    require_authored_passage_scope(original, draft)


@PLACEMENTS
@pytest.mark.parametrize("original,draft", [
    (COLD_RESERVOIR, "With a hot system, open the coolant reservoir."),
    (COLD_RESERVOIR, "Carefully open the coolant reservoir."),
    (COLD_RESERVOIR, "Open the coolant reservoir before the system is cold."),
    (COLD_RESERVOIR, "When the system is not cold, open the coolant reservoir."),
    (COLD_RESERVOIR, "When the system is cold, close the coolant reservoir."),
    (COLD_RESERVOIR, "Open the coolant reservoir when the engine is cold."),
    (COLD_RESERVOIR, "When the system is cold, open the radiator cap."),
    (COLD_RESERVOIR, "When the system is cold and the fan has stopped, open the coolant reservoir."),
    (COLD_FILL, REWRITTEN_FILL.replace("cold", "warm")),
    (COLD_FILL, REWRITTEN_FILL.replace("up to", "above")),
    (COLD_FILL, REWRITTEN_FILL.replace("coolant mixture", "water")),
    (COLD_FILL, REWRITTEN_FILL.replace("radiator surge tank", "expansion tank")),
])
def test_cold_prerequisite_holds_unsafe_rewrites_and_locates_the_failed_passage(in_cell, original, draft):
    source = _scoped_prose_source(original, in_cell=in_cell)
    prompt = build_rewrite_prompt(source, context={}, profile_version=PROFILE)
    response = _scoped_prose_response(prompt, draft)
    result = run(source, response)
    expected = "REWRITE_SAFETY_MUTATION" if "not cold" in draft else "REWRITE_QUALIFIER_MUTATION"
    assert result.error_code == expected
    assert result.document == source
    with pytest.raises(ValueError, match="REWRITE_(CLAUSE|QUALIFIER)_MUTATION"):
        require_authored_passage_scope(original, draft)
    errors = auto.failed_rewrite_passages(source, response, prompt_version=json.loads(prompt)["prompt_version"])
    assert errors == [{"path": response["replacements"][-1]["path"], "code": result.error_code}]


@PLACEMENTS
def test_ambiguous_cold_system_actions_are_retained(in_cell):
    original = "With a cold system, open the coolant reservoir and close the bleed valve."
    source = _scoped_prose_source(original, in_cell=in_cell)
    prompt = build_rewrite_prompt(source, context={}, profile_version=PROFILE)
    assert json.loads(prompt)["slots"][-1]["required_action"] == "retain"
    response = _scoped_prose_response(prompt, COLD_RESERVOIR)
    assert run(source, response).error_code == "REWRITE_QUALIFIER_MUTATION"
    response["replacements"][-1].update(action="retain", text=original, reason="Two cooling operations.")
    assert run(source, response).error_code is None


def test_cold_system_replay_keeps_historical_decision_but_blocks_new_publication():
    source = _scoped_prose_source(COLD_RESERVOIR, in_cell=False)
    previous = "8bf099c0e9330ae8b22885d0c369942e3aed19c5d51ecac8f65f49298e0841ab"
    version = auto._auto_prompt_version(source, context={}, prompt_hash=previous)
    assert version == "full-prose-auto-prompt-v55"
    prompt = build_rewrite_prompt(source, context={}, profile_version=PROFILE)
    response = _scoped_prose_response(prompt, "With a hot system, open the coolant reservoir.")
    old = auto.render_auto(source, response, prompt_version=version)
    historical = auto.validate_auto(source, old, response=response, prompt_version=version)
    assert historical.passed
    assert digest_json(historical.report) == "cfaaa7f80316b30b77f67176c9fbb1908f3b7cb830da0aaa1f61446beed0e964"
    with pytest.raises(ValueError, match="REWRITE_QUALIFIER_MUTATION"):
        auto.require_current_publication_checks(source, old, saved_prompt_version=version)


def test_held_draft_picks_the_safe_coolant_alternative_and_can_replay_the_previous_selection():
    source = document(COLD_RESERVOIR)
    response = {
        "introduction": "This procedure describes coolant reservoir access.",
        "rewrites": [{"slot": 1, "candidates": [
            "Open the reservoir for immediate access.",
            "With a hot system, open the coolant reservoir.",
            "Open the coolant reservoir when the system is cold.",
        ]}],
    }
    profile = HELD_REWRITE_PROFILE
    result = rewrite_ordered_document(source, client=Draft(response), context={}, profile_version=profile)
    assert result.error_code is None
    assert result.document["blocks"][-1]["text"] == response["rewrites"][0]["candidates"][2]
    version = auto._auto_prompt_version(source, context={}, prompt_hash=result.prompt_hash, profile_version=profile)
    assert version == "full-prose-auto-prompt-v55-coolant-v1"
    previous = "efd2a080919e2f16adda468699029278ed2cb793f98fb27704442f5cde2765d4"
    old_version = auto._auto_prompt_version(source, context={}, prompt_hash=previous, profile_version=profile)
    assert old_version == "full-prose-auto-prompt-v55"
    old = auto.render_auto(source, response, prompt_version=old_version, profile_version=profile)
    assert old["blocks"][-1]["text"] == response["rewrites"][0]["candidates"][0]
    with pytest.raises(ValueError, match="REWRITE_QUALIFIER_MUTATION"):
        auto.require_current_publication_checks(source, old, saved_prompt_version=old_version)


def test_cold_prerequisite_keeps_the_pump_action_guard():
    from test_procedure_rewrite_short_actions import LEGACY_SCREEN, REMOVE, SCREEN_REWRITE

    source = document(REMOVE, COLD_RESERVOIR)
    prompt = build_rewrite_prompt(source, context={}, profile_version=PROFILE)
    version = json.loads(prompt)["prompt_version"]
    assert version == "full-prose-auto-prompt-v76-coolant-v1"
    reply = _scoped_prose_response(prompt, "Open the coolant reservoir when the system is cold.")
    reply["replacements"][0]["text"] = SCREEN_REWRITE
    candidate = auto.render_auto(source, reply, prompt_version=version)
    auto.require_current_publication_checks(source, candidate, saved_prompt_version=version)
    reply["replacements"][0]["text"] = LEGACY_SCREEN
    with pytest.raises(ValueError, match="REWRITE_SHORT_PROCEDURE_MUTATION"):
        auto.render_auto(source, reply, prompt_version=version)
