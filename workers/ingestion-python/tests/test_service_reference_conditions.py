"""A single changed condition, device, fluid or location invalidates the instruction."""
import pytest

from autodata_ingestion.procedure_rewrite_auto import _require_conditional_service, require_coolant_condition
from autodata_ingestion.procedure_rewrite_fidelity import conditional_service_facts, procedure_facts
from autodata_ingestion.service_procedure_scope import service_procedure_facts


_ISOLATE = (
    "If several smart devices are present, as illustrated below, each supplies a separate reference voltage. "
    "In that case, disconnect every other smart device and the master controller before checking "
    "that voltage at the device under test."
)
_FILL = "With a cold system, add prepared coolant mix to reach the fill mark in the radiator’s surge tank."


@pytest.mark.parametrize("before,after", [
    ("several", "no"),
    ("each", "one"),
    ("every other smart device", "every smart device"),
    ("and the master controller", "or the master controller"),
    ("before", "after"),
    ("device under test", "controller"),
])
def test_reference_voltage_requires_isolation_first(before, after):
    assert conditional_service_facts(_ISOLATE) == ("isolate_reference_voltage",)
    changed = _ISOLATE.replace(before, after)
    assert conditional_service_facts(changed) is None
    with pytest.raises(ValueError, match="REWRITE_PROCEDURE_CONDITION_MUTATION"):
        _require_conditional_service({"text": _ISOLATE, "path": "/blocks/0/text"}, {"blocks": [{"text": changed}]})


@pytest.mark.parametrize("before,after", [
    ("cold", "hot"),
    ("cold system", "cold engine"),
    ("coolant mix", "water"),
    ("to reach", "to exceed"),
    ("fill mark", "drain mark"),
    ("surge tank", "inlet"),
])
def test_mixture_stays_bound_to_the_cold_system_and_radiator_tank(before, after):
    original = "When the system is cold, add the coolant mixture to the fill line on the radiator surge tank."
    assert service_procedure_facts(original) == service_procedure_facts(_FILL)
    require_coolant_condition(original, _FILL)
    with pytest.raises(ValueError, match="REWRITE_QUALIFIER_MUTATION"):
        require_coolant_condition(original, _FILL.replace(before, after))


@pytest.mark.parametrize("altered", [
    "Drain coolant from the radiator.",
    "Drain oil from the cooling circuit.",
    "Fill the cooling system.",
    "Drain coolant from the cooling circuit only if hot.",
])
def test_cooling_circuit_drain_retains_fluid_action_and_system(altered):
    expected = procedure_facts("Drain the cooling system.")
    assert expected == ("fluid", "drain", "cooling system")
    assert procedure_facts("Drain coolant from the cooling circuit.") == expected
    assert procedure_facts(altered) != expected
