"""Synthetic multi-title hose steps, including punctuation and callout variants."""
from hashlib import sha256
import json

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion.authored_procedure_scope import (
    correct_authored_procedure_step, recast_coolant_hose_routes,
    require_authored_passage_scope, require_authored_procedure_scope,
)
from autodata_ingestion.retained_inline_article_links import INLINE_LINKS_FIELD
from autodata_ingestion.workshop_quality import require_workshop_revision, shared_phrase_count
from test_procedure_rewrite_full import document, response


FLUID = "Engine Coolant"
BLEED = f"{FLUID} Air Bleed"
TITLE = f"{BLEED} Pipe Replacement"
END = f"{FLUID} Thermostat Housing Pipe"
VALVE = f"{FLUID} Flow Control Valve"
RADIATOR = "Engine Radiator"
TANK = "Radiator Surge Tank"
PUMP = "Water Pump"
INLET = "Water Inlet Pipe"
ROUTES = (
    f"{TITLE} ({VALVE} to {END})",
    f"{TITLE} ({RADIATOR} to {TANK} to {END})",
    f"{TITLE} ({PUMP} to {INLET})",
)


def hose_action(action="Remove"):
    references = f"{TITLE}, {ROUTES[0]}, {ROUTES[1]}, or {ROUTES[2]}"
    return f"{BLEED} Hose (42) @ {PUMP} » {action} — {references}"


@pytest.mark.parametrize("action,relation", (("Remove", "from"), ("Install", "at")))
def test_complete_unlinked_reference_keeps_the_procedure_and_all_routes(action, relation):
    original = hose_action(action)
    compact = original.replace(" (42) @ ", "(42)@").replace(" » ", "»").replace(" — ", "— ")
    wording = recast_coolant_hose_routes(original)
    assert recast_coolant_hose_routes(compact) == wording
    assert wording.startswith(f"{action} the hose (42) {relation} the water pump.")
    assert wording.count(TITLE) == 1
    assert "general procedure or the version for your route" in wording
    assert "valve that controls the flow of engine coolant to the pipe on the thermostat housing" in wording
    assert "engine radiator through its surge tank and ends at that same pipe" in wording
    assert "from the water pump to the pipe at the water inlet" in wording
    assert correct_authored_procedure_step(original, wording) is None
    assert shared_phrase_count(original, wording) <= 6

    source = document(original)
    prompt = json.loads(auto.build_auto_prompt(source, context={}, include_unique_tokens=True))
    reply = response(wording, introduction="This procedure covers engine cooling service.")
    guard = prompt["prompt_version"]
    candidate = auto.render_auto(source, reply, prompt_version=guard)
    assert auto.validate_auto(source, candidate, response=reply, prompt_version=guard).passed
    auto.require_current_publication_checks(source, candidate, saved_prompt_version=guard)
    paths = ["/blocks/0/text"]
    auto.require_required_procedure_actions(source, candidate, rewritten_paths=paths)
    auto.require_component_installation_modality(source, candidate, rewritten_paths=paths)
    require_authored_procedure_scope(source, candidate, rewritten_paths=paths)
    require_workshop_revision(source, candidate, "synthetic")


@pytest.mark.parametrize("before,after", (
    ("Remove", "Open"), (PUMP, "Auxiliary Pump"), (VALVE, "Coolant Valve"), (END, "Housing"),
    (TANK, "Expansion Tank"), (INLET, "Outlet Pipe"), (RADIATOR, "Heater Core"),
    (ROUTES[0], ROUTES[1]), (f"{ROUTES[0]}, {ROUTES[1]}", f"{ROUTES[1]}, {ROUTES[0]}"),
    (f"{TANK} to ", ""), (f"{TITLE}, ", ""), (f", or {ROUTES[2]}", ""),
    (f", {ROUTES[0]}, {ROUTES[1]}, or {ROUTES[2]}", ""), (" or ", " and "),
    ("(42)", "(42) and Clip (43)"), ("Hose", "Pipe"), (" @ ", " near "),
))
def test_unmatched_source_facts_cannot_authorize_a_compact_reference(before, after):
    original = hose_action()
    changed = original.replace(before, after, 1)
    assert changed != original
    assert recast_coolant_hose_routes(changed) is None
    with pytest.raises(ValueError, match="REWRITE_CLAUSE_MUTATION"):
        require_authored_passage_scope(changed, recast_coolant_hose_routes(original))


@pytest.mark.parametrize("before,after", (
    ("Remove", "Install"), ("(42)", "(45)"), ("from the water pump", "from the radiator"),
    (TITLE, "Coolant Pipe Service"), ("general procedure or ", ""), ("engine coolant", "fuel"),
    ("through its surge tank", "before its surge tank"), ("at that same pipe", "at the pump"),
    ("thermostat housing", "heater core"), ("water inlet", "water outlet"),
    ("The third", "A fourth"), ("water inlet.", "water inlet. Also drain the radiator."),
))
def test_only_the_exact_complete_recast_can_replace_the_authored_reference_block(before, after):
    original = hose_action()
    wording = recast_coolant_hose_routes(original)
    changed = wording.replace(before, after, 1)
    assert changed != wording
    with pytest.raises(ValueError, match="REWRITE_CLAUSE_MUTATION"):
        require_authored_passage_scope(original, changed)


def test_legacy_reference_and_authored_links_remain_bound_to_their_paths():
    original = hose_action()
    wording = recast_coolant_hose_routes(original)
    legacy = correct_authored_procedure_step(original, "Remove the hose.")
    assert legacy.endswith(original.split(" — ")[1] + ".")
    require_authored_passage_scope(original, legacy)

    source = document(original, "See " + ROUTES[1] + ".")
    binding = {
        "block_id": "p0", "item_index": -1, "label": ROUTES[1],
        "label_sha256": sha256(ROUTES[1].encode()).hexdigest(),
        "authored_id_sha256": "a" * 64, "target_ref_sha256": "b" * 64,
    }
    source[INLINE_LINKS_FIELD] = [binding]
    candidate = document("Introduction.", wording, source["blocks"][1]["text"])
    with pytest.raises(ValueError, match="REWRITE_INLINE_ARTICLE_LINK_MUTATION"):
        require_authored_procedure_scope(source, candidate, rewritten_paths=["/blocks/0/text"])
    binding["block_id"] = "p1"
    require_authored_procedure_scope(source, candidate, rewritten_paths=["/blocks/0/text"])
