"""Preserve exact actions when rewording short compound steps."""

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from autodata_ingestion import procedure_rewrite as rewrite
from autodata_ingestion import procedure_rewrite_auto as auto
from test_procedure_rewrite_full import Draft, document, response


RUN = "Start the engine and allow it to run until the fixture indicator goes off."
REMOVE = "Remove the bolts and the fluid pump screen and return tube."
RUN_REWRITE = "Start the engine. Keep it running until the fixture indicator turns off."
REMOVE_REWRITE = "Remove the bolts. Remove the fluid pump screen and return tube as well."


@pytest.mark.parametrize("wording", (
    "Run the engine until the fixture indicator goes off.",
    "Start the pump and allow it to run until the fixture indicator goes off.",
    "Start the engine and let it run until the fixture indicator comes on.",
    RUN[:-1] + ", unless the valve is closed.",
    REMOVE.replace(" and the ", " or the "),
    REMOVE[:-1] + " without moving the panel.",
))
def test_recast_leaves_unclassified_steps_to_existing_rules(wording):
    assert auto.recast_short_procedure(wording) is None


@pytest.mark.parametrize("profile", (auto.PROFILE, auto.SOURCE_BOUND_REWRITE_PROFILE))
def test_fresh_prompt_binds_both_actions_and_recognizes_the_previous_hash(profile):
    source = document(RUN, REMOVE)
    prompt = auto.build_auto_prompt(source, context={}, profile_version=profile)
    payload = json.loads(prompt)
    version = payload["prompt_version"]
    assert version == auto._SHORT_ACTION_PROMPT_VERSION
    assert [slot["required_text"] for slot in payload["slots"]] == [RUN_REWRITE, REMOVE_REWRITE]
    assert auto._auto_prompt_version(
        source, context={}, prompt_hash=sha256(prompt.encode()).hexdigest(), profile_version=profile,
    ) == version
    if profile == auto.PROFILE:
        previous = auto._encode_prompt_with_technical_tokens(
            auto._auto_prompt_payload_v66(source, context={}), retain_standalone_notes=True,
        )
    else:
        previous = auto._build_source_bound_prompt(
            source, preserve_notes=True, procedure_fidelity=True, allow_drain_subject=True,
            allow_rotation_removal=True, allow_optional_observation=True, allow_spaced_rotation=True,
            include_technical_tokens=True, retain_standalone_notes=True,
        )
    assert auto._auto_prompt_version(
        source, context={}, prompt_hash=sha256(previous.encode()).hexdigest(), profile_version=profile,
    ) == json.loads(previous)["prompt_version"]
    draft = response(RUN_REWRITE, REMOVE_REWRITE, introduction="This article describes service procedures.")
    rewritten = auto.render_auto(source, draft, prompt_version=version, profile_version=profile)
    assert auto.validate_auto(
        source, rewritten, response=draft, prompt_version=version, profile_version=profile,
    ).passed
    auto.require_current_publication_checks(source, rewritten, saved_prompt_version=version)

    for index, text in (
        (0, "Keep the engine running until the fixture indicator turns off."),
        (0, RUN_REWRITE.replace("turns off", "turns on")),
        (1, "Remove the fluid pump screen and return tube."),
        (1, REMOVE_REWRITE.replace("return tube", "feed tube")),
    ):
        checked = deepcopy(rewritten)
        checked["blocks"][index + 1]["text"] = text
        with pytest.raises(ValueError, match="^REWRITE_SHORT_PROCEDURE_MUTATION$"):
            auto.require_current_publication_checks(source, checked, saved_prompt_version=version)


BELT = "Rotate the accessory drive belt tensioner counter clockwise and remove the accessory drive belt."
BELT_REWRITE = "Turn the belt tensioner for the accessory drive counterclockwise. Then take off the belt."
LEGACY_SCREEN = "Take out the bolts. Remove the fluid pump’s screen and its return tube."
SCREEN_REWRITE = "Take out the bolts. Remove both fluid pump parts: the screen and the return tube."


@pytest.mark.parametrize("direction", ("counter clockwise", "anti-clockwise"))
def test_component_action_recasts_split_rotation_only_for_the_matching_accessory_belt(direction):
    assert auto.recast_component_action(BELT.replace("counter clockwise", direction)) == BELT_REWRITE


@pytest.mark.parametrize("fluid", ("oil", "fuel", "fluid"))
@pytest.mark.parametrize("tube", ("pickup", "feed", "return"))
def test_component_action_keeps_the_specific_pump_and_tube(fluid, tube):
    original = f"Remove the bolts and the {fluid} pump screen and {tube} tube."
    expected = f"Take out the bolts. Remove both {fluid} pump parts: the screen and the {tube} tube."
    assert auto.recast_component_action(original) == expected
    assert auto.recast_component_action(original, pump_actions=False) == (
        f"Take out the bolts. Remove the {fluid} pump’s screen and its {tube} tube."
    )


@pytest.mark.parametrize("original", (
    BELT.replace("counter clockwise", "clockwise"),
    BELT.replace("counter clockwise", "counterclockwise"),
    BELT.replace("accessory drive belt tensioner", "timing belt tensioner"),
    BELT.replace("remove the accessory drive belt", "remove the timing belt"),
    BELT[:-1] + " with the engine stopped.",
    REMOVE.replace("return tube", "supply tube"),
    REMOVE.replace("fluid pump", "water pump"),
    REMOVE.replace("bolts", "nuts"),
    REMOVE[:-1] + " and the seal.",
    RUN,
))
def test_component_action_leaves_other_procedures_to_the_existing_prompt(original):
    assert auto.recast_component_action(original) is None
    source = document(original)
    previous = auto._base_auto_prompt(source, context={}, profile_version=auto.PROFILE, include_unique_tokens=True)
    assert auto.build_auto_prompt(source, context={}, include_unique_tokens=True) == auto._workshop_prompt(
        previous, phrase_guidance=True, field_guidance=True,
    )


@pytest.mark.parametrize("profile,previous_hash", [
    (auto.PROFILE, "eb0e06e0bdb82aa1411285a8378c8a4982c48213c1f1d44397888e131d507d7b"),
    (auto.SOURCE_BOUND_REWRITE_PROFILE, "46c8a941b5e5a9d0a2c86cbd0d5f30467bc570be388047e50192d99f67e632ac"),
    (auto.PUBLISHED_REWRITE_PROFILE, "2338ddace4c5d19b213c12a60953a5a7f967d15327efa1c50ee2ba2b109e53a0"),
])
def test_component_action_prompt_replays_prior_slots_and_preserves_other_recasts(profile, previous_hash):
    source = document(BELT, REMOVE, RUN, "Inspect the cover for damage.")
    context = {"link_labels": {}} if profile == auto.PUBLISHED_REWRITE_PROFILE else {}
    options = {"context": context, "profile_version": profile}
    previous = auto._workshop_prompt(auto._base_auto_prompt(source, include_unique_tokens=True, **options))
    assert sha256(previous.encode()).hexdigest() == previous_hash
    prior_version = auto._auto_prompt_version(source, prompt_hash=previous_hash, **options)
    assert prior_version == auto._SHORT_ACTION_PROMPT_VERSION
    old_belt = "Turn the accessory drive belt tensioner counterclockwise, then take off the accessory drive belt."
    tail = (RUN_REWRITE, "Check the cover for damage.")
    intro = "This article describes service procedures."
    prior = response(old_belt, REMOVE_REWRITE, *tail, introduction=intro)
    saved = auto.render_auto(source, prior, prompt_version=prior_version, profile_version=profile)
    historical = auto.validate_auto(source, saved, response=prior, prompt_version=prior_version, profile_version=profile)
    assert historical.passed and historical.report["validator_version"] == "full-prose-auto-validator-v65"

    component_hash = {
        auto.PROFILE: "2b05330241abc783c8fe90cdc49bc4b5f941571769d6bd155dcb258a5cd724f5",
        auto.SOURCE_BOUND_REWRITE_PROFILE: "4e4e6440cc7559261bac7a862eec8eff2fd5359338461968cb16e093190b9fc1",
        auto.PUBLISHED_REWRITE_PROFILE: "cea4d9a60d510d725bd422dd1111686552032777f336ac6feed2546734a104e6",
    }[profile]
    component = auto._auto_prompt_version(source, prompt_hash=component_hash, **options)
    assert component == auto._COMPONENT_ACTION_PROMPT_VERSION
    old_reply = response(BELT_REWRITE, LEGACY_SCREEN, *tail, introduction=intro)
    archived = auto.render_auto(source, old_reply, prompt_version=component, profile_version=profile)
    checked = auto.validate_auto(source, archived, response=old_reply, prompt_version=component, profile_version=profile)
    assert checked.passed and checked.report["validator_version"] == "full-prose-auto-validator-v70"
    auto.require_current_publication_checks(source, archived, saved_prompt_version=component)

    current = json.loads(rewrite.build_rewrite_prompt(source, **options))
    assert current["prompt_version"] == "full-prose-auto-prompt-v76"
    assert [slot["required_text"] for slot in current["slots"][:2]] == [BELT_REWRITE, SCREEN_REWRITE]
    assert current["slots"][2:] == json.loads(previous)["slots"][2:]
    draft = response(BELT_REWRITE, SCREEN_REWRITE, *tail, introduction=intro)
    result = rewrite.rewrite_ordered_document(source, client=Draft(draft), **options)
    assert result.error_code is None
    assert auto._auto_prompt_version(source, prompt_hash=result.prompt_hash, **options) == current["prompt_version"]
    assert [block["text"] for block in result.document["blocks"][1:]] == [BELT_REWRITE, SCREEN_REWRITE, *tail]
    auto.require_current_publication_checks(source, result.document, saved_prompt_version=current["prompt_version"])


@pytest.mark.parametrize("index,altered", (
    (0, BELT_REWRITE.replace("counterclockwise", "clockwise")),
    (0, BELT_REWRITE.replace("belt tensioner", "belt pulley")),
    (0, BELT_REWRITE.replace("take off the belt", "take off the tensioner")),
    (1, SCREEN_REWRITE.replace("bolts", "nuts")),
    (1, SCREEN_REWRITE.replace("fluid pump", "fuel pump")),
    (1, SCREEN_REWRITE.replace("return tube", "feed tube")),
    (1, SCREEN_REWRITE.replace("screen and the ", "")),
    (1, LEGACY_SCREEN),
))
def test_component_action_checks_both_the_model_reply_and_the_saved_document(index, altered):
    source = document(BELT, REMOVE)
    version = "full-prose-auto-prompt-v76"
    draft = response(BELT_REWRITE, SCREEN_REWRITE, introduction="This article describes service procedures.")
    with pytest.raises(ValueError, match="REWRITE_SHORT_PROCEDURE_MUTATION"):
        auto.render_auto(source, draft, prompt_version=auto._COMPONENT_ACTION_PROMPT_VERSION)
    candidate = auto.render_auto(source, draft, prompt_version=version)
    draft["replacements"][index]["text"] = altered
    error = "REWRITE_ROTATION_DIRECTION_MUTATION" if index == 0 else "REWRITE_SHORT_PROCEDURE_MUTATION"
    with pytest.raises(ValueError, match=f"^{error}$"):
        auto.render_auto(source, draft, prompt_version=version)
    candidate["blocks"][index + 1]["text"] = altered
    with pytest.raises(ValueError, match=f"^{error}$"):
        auto.require_current_publication_checks(source, candidate, saved_prompt_version=version)


@pytest.mark.parametrize("instruction", [BELT, REMOVE])
@pytest.mark.parametrize("tool,parts,version", (
    (False, False, "full-prose-auto-prompt-v72"),
    (False, True, "full-prose-auto-prompt-v73"),
    (True, False, "full-prose-auto-prompt-v74"),
    (True, True, "full-prose-auto-prompt-v75"),
))
def test_component_recast_preserves_service_labels_and_single_use_parts(tool, parts, version, instruction):
    from test_service_label_retention import TOOL, service_reply
    from test_single_use_part_labels import HEADING, LABELS

    texts = ["Special Tool", TOOL] if tool else []
    if parts:
        texts.extend([HEADING, "list"])
    source = document(*texts, instruction)
    if parts:
        listing = source["blocks"][-2]
        listing.pop("text")
        listing.update(type="unordered_list", items=list(LABELS))
    if instruction == REMOVE:
        base = auto._base_auto_prompt(source, context={}, profile_version=auto.PROFILE, include_unique_tokens=True)
        old = auto._workshop_prompt(base, component_actions=True, pump_actions=False)
        assert auto._auto_prompt_version(source, context={}, prompt_hash=sha256(old.encode()).hexdigest()) == version
        archived = auto.render_auto(source, service_reply(json.loads(old)), prompt_version=version)
        assert archived["blocks"][-1]["text"] == LEGACY_SCREEN
        auto.require_current_publication_checks(source, archived, saved_prompt_version=version)
        version = auto._PUMP_ACTION_VERSIONS[version]
    prompt = auto.build_auto_prompt(source, context={}, include_unique_tokens=True)
    assert auto._auto_prompt_version(source, context={}, prompt_hash=sha256(prompt.encode()).hexdigest()) == version
    draft = service_reply(json.loads(prompt))
    candidate = auto.render_auto(source, draft, prompt_version=version)
    assert candidate["blocks"][-1]["text"] == (BELT_REWRITE if instruction == BELT else SCREEN_REWRITE)
    auto.require_current_publication_checks(source, candidate, saved_prompt_version=version)
    if tool:
        altered = deepcopy(candidate)
        altered["blocks"][2]["text"] += " Fixture"
        with pytest.raises(ValueError, match="^REWRITE_SERVICE_LABEL_MUTATION$"):
            auto.require_current_publication_checks(source, altered, saved_prompt_version=version)
    if parts:
        altered = deepcopy(candidate)
        altered["blocks"][-2]["items"][0] = "Fixture Mount Bolt[2x]"
        with pytest.raises(ValueError, match="^REWRITE_SINGLE_USE_PARTS_MUTATION$"):
            auto.require_current_publication_checks(source, altered, saved_prompt_version=version)
