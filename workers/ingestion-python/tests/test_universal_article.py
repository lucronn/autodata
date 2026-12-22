"""Synthetic ordered articles only. Both providers enter at this boundary."""
from copy import deepcopy

import pytest

from autodata_ingestion.universal_article import extract_article, service_blocks


def document(*blocks):
    ordered = []
    for index, block in enumerate(blocks, 1):
        if isinstance(block, str):
            block = {"type": "paragraph", "text": block}
        ordered.append({"block_id": f"b{index}", "source_order": index, **block})
    return {"blocks": ordered}


def heading(text):
    return {"type": "heading", "text": text}


def test_procedure_keeps_phase_binding_tools_and_explicit_image_reference():
    source = document(
        "Prerequisites", "Switch off the ignition.", heading("Special tools"), "J-35616 Test probe",
        heading("Removal procedure"), {"type": "callout", "label": "WARNING", "text": "Wait 2 minutes."},
        {"type": "ordered_list", "start": 3, "items": [
            "Use J-35616 at the connector in Fig. 2.", {"number": 7, "text": "Remove the fastener."},
        ]},
        {"type": "image", "caption": "Figure 2. Exploded view", "status": "available", "asset_id": "private"},
        heading("Installation"), {"type": "step", "text": "Tighten the bolt to 25 lb ft (34 N m)."},
        heading("Post-service verification"), "Confirm operation.",
    )
    before = deepcopy(source)
    result = extract_article(source, title="Cover replacement", context={
        "year": 2020, "make": "Example", "model": "Car", "engine_displacement_l": 2.0, "drivetrain": "RWD",
    })
    assert source == before
    assert result["schema_version"] == "1.0" and result["doc_type"] == "procedure"
    assert result["applicability"]["makes_models"] == ["Example Car"]
    assert result["applicability"]["years"] == "2020"
    assert result["applicability"]["engines"] == ["2.0 L"]
    assert result["applicability"]["drivetrains"] == ["RWD"]
    assert result["prerequisites"] == ["Switch off the ignition."]
    assert result["post_service_verification"] == ["Confirm operation."]
    assert result["tools_and_materials"]["special_tools"] == [
        {"tool_id": "J-35616", "name": "Test probe", "purpose": None}
    ]
    assert result["safety_and_alerts"] == [{"severity": "warning", "scope": "removal", "text": "Wait 2 minutes."}]
    removal, installation = result["service_procedures"]
    assert [removal["phase"], installation["phase"]] == ["removal", "installation"]
    assert [item["step"] for item in removal["steps"]] == [3, 7]
    assert removal["steps"][0]["media_ref"] == "b8" and removal["steps"][0]["tool_refs"] == ["J-35616"]
    assert removal["steps"][1]["media_ref"] is None
    assert installation["steps"][0]["inline_specs"] == ["25 lb ft", "34 N m"]
    assert result["media"] == [
        {"ref_id": "b8", "media_type": "exploded_view", "caption": "Figure 2. Exploded view", "callouts": []}
    ]


def test_diagnostic_retains_test_conditions_branches_and_pinouts():
    source = document(
        heading("System overview"), "A single control module manages the circuit.",
        heading("Connector X1"), {"type": "table", "columns": ["Pin", "Wire color", "Circuit", "Expected reading"],
                                  "rows": [{"cells": ["14", "VT/WH", "Data", "1–12 V"]}]},
        heading("Circuit testing"), "Setup: Ignition on.", {"type": "step", "number": 2, "text": "Probe terminal 14."},
        "Expected normal: 12 V.", "If abnormal: Test circuit 23.", "Decision notes: Verify U0100 and B1234-23.",
        heading("Electrical specifications"), "Resting voltage: 12 V",
    )
    result = extract_article(source, title="U0100 diagnosis", category="Electrical", component="Network")
    assert result["doc_type"] == "diagnostic"
    assert result["identifiers"] == {
        "dtcs": ["U0100", "B1234-23"], "system_category": "Electrical", "subsystems": ["Network"],
        "bulletin_number": None,
    }
    assert result["system_theory"][0]["topic"] == "System overview"
    assert result["pinouts_and_circuits"] == [
        {"connector_name": "Connector X1", "pins": [
            {"pin": "14", "wire_color": "VT/WH", "circuit": "Data", "expected_reading": "1–12 V"},
        ]},
    ]
    assert result["specifications"]["electrical_and_testing"] == [
        {"parameter": "Resting voltage", "expected_value": "12 V", "conditions": None},
    ]
    assert result["diagnostic_workflows"] == [{
        "heading": "Circuit testing", "setup": "Ignition on.", "decision_notes": ["Verify U0100 and B1234-23."],
        "steps": [{"step": 2, "action": "Probe terminal 14.", "expected_normal": "12 V.",
                   "if_abnormal": "Test circuit 23.", "media_ref": None}],
    }]


@pytest.mark.parametrize("blocks", [
    [heading("Removal"), {"type": "step", "text": "Disconnect the controller."},
     heading("Circuit testing"), {"type": "step", "text": "Probe the disconnected connector."},
     heading("Installation"), {"type": "step", "text": "Reconnect the controller."}],
    [{"type": "step", "text": "Remove the lock."}, "If the housing is cracked, stop here.",
     {"type": "step", "text": "Remove the valve."}],
    [heading("Circuit testing"), "Probe the connector.", "Setup: Disconnect the battery."],
    [heading("Circuit testing"), "Probe the connector.", "Decision notes: If the lamp lights, stop.",
     {"type": "step", "text": "Check the fuse."}],
    [heading("Circuit testing"), "Test the circuit.", "Prerequisites: Disconnect the battery."],
    [heading("Final checks"), "Verify the latch.", heading("Removal"), "Disconnect the cable."],
    [heading("Final checks"), "Check the torque.", heading("Testing"), "Test the switch."],
])
def test_mixed_sections_that_would_move_instructions_use_ordered_reader(blocks):
    source = document(*blocks)
    for conservative in (False, True):
        with pytest.raises(ValueError, match="ARTICLE_SCHEMA_UNSUPPORTED"):
            extract_article(source, title="Control module service", conservative=conservative)


def test_diagnosis_then_repair_and_verification_keep_their_original_sequence():
    source = document(
        heading("System overview"), "The controller powers the lamp.",
        heading("Testing"), "Setup: Switch on the ignition.", "Check the lamp.",
        "Decision notes: Replace the lamp if dark.",
        heading("Removal"), "Disconnect the lamp.", heading("Installation"), "Connect the new lamp.",
        heading("Final checks"), "Verify operation.", heading("Specifications"), "Supply: 12 V",
    )
    result = extract_article(source, title="Lamp replacement")
    assert result["diagnostic_workflows"][0]["steps"][0]["action"] == "Check the lamp."
    assert [p["phase"] for p in result["service_procedures"]] == ["removal", "installation"]
    assert result["post_service_verification"] == ["Verify operation."]
    assert result["specifications"]["electrical_and_testing"][0]["expected_value"] == "12 V"


def test_bulletin_preserves_explicit_applicability_and_uses_approved_prose():
    source = document(
        "Years: 2015 to 2019", "Models: Example Sedan", "VIN range: A001 to A200", "Exclusions: Sport",
        heading("Condition"), "Drivers report a noise.", "Cause: A loose clip vibrates.",
        {"type": "table", "columns": ["Old part number", "New part number", "Description"],
         "rows": [["X-12", "X-14", "Clip"]]},
        heading("Service procedure"), "Replace the clip with X-14.",
    )
    draft = deepcopy(source)
    draft["blocks"][5]["text"] = "A rattle may be audible."
    draft["blocks"][6]["text"] = "The clip can move because it is loose."
    draft["blocks"].insert(0, {"type": "paragraph", "block_id": "full-prose:introduction:test",
                               "text": "This repair addresses a reported rattle."})
    result = extract_article(draft, source_document=source, title="TSB 22-01A", context={"year": 2019})
    assert result["doc_type"] == "tsb"
    assert result["summary"] == "This repair addresses a reported rattle."
    assert result["identifiers"]["bulletin_number"] == "22-01A"
    assert result["applicability"] == {
        "years": "2015 to 2019", "makes_models": ["Example Sedan"], "vin_ranges": ["A001 to A200"],
        "exclusions": "Sport", "engines": [], "drivetrains": [], "transmissions": [],
    }
    assert result["tsb_context"] == {
        "customer_concern": "A rattle may be audible.", "root_cause": "The clip can move because it is loose.",
        "affected_parts": [{"old_part_number": "X-12", "new_part_number": "X-14", "description": "Clip"}],
    }
    assert result["service_procedures"][0]["steps"][0]["action"] == "Replace the clip with X-14."


def test_specification_keeps_units_stages_and_conditions_without_inventing_steps():
    source = document(
        {"type": "table", "columns": ["Fastener", "Torque", "Sequence/angle", "Notes"],
         "rows": [["Hub nut", "110 N·m", "Stage 2: 45°", "Use a new nut."]]},
        {"type": "table", "rows": [["Parameter", "Value", "Conditions"],
         ["Coolant", {"blocks": [{"type": "paragraph", "text": "6.1 L"}]}, "Dry engine"]]},
    )
    result = extract_article(source, title="Vehicle specifications")
    assert result["doc_type"] == "specification"
    assert result["specifications"] == {
        "torque": [{"fastener": "Hub nut", "value": "110 N·m", "sequence_or_angle": "Stage 2: 45°",
                    "notes": "Use a new nut."}],
        "electrical_and_testing": [],
        "mechanical_and_fluids": [{"parameter": "Coolant", "value": "6.1 L", "conditions": "Dry engine"}],
    }
    assert not result["service_procedures"] and not result["diagnostic_workflows"]


def test_table_labels_do_not_replace_vehicle_qualifiers_or_local_conditions():
    source = document(
        heading("Steel wheels only"),
        {"type": "table", "label": "Wheel fasteners", "columns": ["Fastener", "Torque", "Notes"],
         "rows": [["Lug nut", "110 N·m", "Use dry threads."]]},
        heading("Aluminum wheels only"),
        {"type": "table", "label": "Wheel fasteners", "columns": ["Fastener", "Torque"],
         "rows": [["Lug nut", "100 N·m"]]},
        heading("With towing package"),
        {"type": "table", "caption": "Trailer connector", "columns": ["Pin", "Circuit"],
         "rows": [["A", "Ground"]]},
        heading("Without towing package"),
        {"type": "table", "label": "Coolant", "columns": ["Parameter", "Value", "Conditions"],
         "rows": [["Capacity", "6 L", "Dry engine"]]},
    )
    result = extract_article(source, title="Vehicle specifications")
    assert [row["notes"].splitlines() for row in result["specifications"]["torque"]] == [
        ["Steel wheels only", "Wheel fasteners", "Use dry threads."],
        ["Aluminum wheels only", "Wheel fasteners"],
    ]
    assert result["pinouts_and_circuits"][0]["connector_name"] == "With towing package\nTrailer connector"
    fluid = result["specifications"]["mechanical_and_fluids"][0]
    assert fluid["conditions"] == "Without towing package\nCoolant\nDry engine"


@pytest.mark.parametrize(("label", "columns", "row"), [
    ("Special tools", ["Tool ID", "Name"], ["J-2", "Socket"]),
    ("Affected parts", ["Old part number", "New part number"], ["XF", "XY"]),
])
def test_tables_without_a_condition_field_retain_the_ordered_variant_heading(label, columns, row):
    table = {"type": "table", "label": label, "columns": columns, "rows": [row]}
    assert extract_article(document(table), title="TSB 123")["doc_type"] == "tsb"
    with pytest.raises(ValueError, match="ARTICLE_SCHEMA_UNSUPPORTED"):
        extract_article(document(heading("Steel wheels only"), table), title="TSB 123")


def test_maintenance_supplies_and_alerts_do_not_become_steps():
    source = document(
        heading("Consumables"), {"type": "unordered_list", "items": ["DOT 3 brake fluid"]},
        heading("One-time-use parts"), "Crush washer", "Caution: Avoid paint contact.",
        heading("Bleeding"), {"type": "step", "text": "Open the bleeder."},
    )
    result = extract_article(source, title="Brake fluid maintenance")
    assert result["doc_type"] == "maintenance"
    assert result["tools_and_materials"]["consumables"] == ["DOT 3 brake fluid"]
    assert result["tools_and_materials"]["one_time_use_parts"] == ["Crush washer"]
    assert result["safety_and_alerts"][0]["text"] == "Avoid paint contact."
    assert result["service_procedures"][0]["phase"] == "bleeding"


def test_theory_filters_only_standalone_admin_blocks_and_does_not_mutate_source():
    source = document(
        heading("Revision history"), {"type": "table", "columns": ["Version", "Date", "Changes"],
                                      "rows": [["2", "2021", "Revised"]]},
        "Follow normal SI diagnostics.", "© 2021 Example. All rights reserved.",
        heading("Charging circuit"), "The controller uses revision 2 of the power board.",
        "Follow normal SI diagnostics if current exceeds 2 A.",
    )
    assert service_blocks(source) == source["blocks"][4:]
    result = extract_article(source, title="System overview")
    assert result["doc_type"] == "theory"
    assert result["system_theory"] == [{
        "topic": "Charging circuit", "points": [source["blocks"][5]["text"], source["blocks"][6]["text"]],
    }]
    assert result["summary"] is None and not result["service_procedures"]


@pytest.mark.parametrize("block", [
    {"type": "unknown", "text": "Unsupported"},
    {"type": "table", "columns": ["C1", "C2"], "rows": [["a", "b"]]},
    {"type": "paragraph", "text": "Inspect.", "images": [{"asset_id": "unbound"}]},
    {"type": "ordered_list", "items": [{"text": "Inspect.", "blocks": [{"type": "step", "text": "Nested"}]}]},
    {"type": "table", "columns": ["Pin", "Circuit"], "rows": [[{"text": "1", "rowspan": 2}, "A"]]},
])
def test_unsupported_structure_falls_back_without_dropping_content(block):
    with pytest.raises(ValueError, match="ARTICLE_SCHEMA_UNSUPPORTED"):
        extract_article(document(block), title="Example")


def test_conservative_retry_preserves_image_text_and_refuses_ambiguous_figure_binding():
    source = document(
        {"type": "step", "text": "See Fig. 1."},
        {"type": "image", "caption": "Figure 1", "alt": "Connector X2"},
        {"type": "image", "caption": "Figure 1", "alt": "Connector X3"},
    )
    result = extract_article(source, title="Door", conservative=True)
    assert result["media"][0]["caption"] == "Figure 1\nConnector X2"
    assert result["service_procedures"][0]["steps"][0]["media_ref"] is None
    source["blocks"][0]["block_id"] = "different"
    with pytest.raises(ValueError, match="ARTICLE_SCHEMA_UNSUPPORTED"):
        extract_article(source, title="Door", source_document=document({"type": "step", "text": "Inspect."}))


def test_heading_chain_and_image_only_labels_keep_their_bound_values():
    source = document(
        heading("Variant 1.8 L"), heading("Connector X12"), heading("Removal"),
        {"type": "step", "text": "Unplug the connector."},
        {"type": "image", "caption": "Lock tab"},
        heading("Circuit 201"), {"type": "image", "caption": "Schematic"},
        heading("Battery 2"), {"type": "callout", "label": "WARNING", "text": "Avoid contact."},
    )
    result = extract_article(source, title="Connector removal")
    assert result["service_procedures"][0]["heading"] == "Variant 1.8 L\nConnector X12\nRemoval"
    assert result["service_procedures"][0]["steps"][0]["media_ref"] == "b5"
    assert result["media"][1]["caption"] == "Circuit 201\nSchematic"
    assert result["safety_and_alerts"][0]["text"] == "Battery 2\nAvoid contact."


@pytest.mark.parametrize("blocks", [[], [heading("Revision history")], [heading("Connector X2")],
                                     ["Inspect the bracket.", heading("RH on 2021 models")]])
def test_empty_or_unattached_sections_use_the_ordered_reader(blocks):
    with pytest.raises(ValueError, match="ARTICLE_SCHEMA_UNSUPPORTED"):
        extract_article(document(*blocks), title="Brake service")


def test_warning_label_and_danger_text_keep_their_severity_and_all_qualifiers():
    source = document(
        heading("Installation"),
        {"type": "callout", "label": "WARNING: High voltage", "text": "Disconnect battery 2."},
        {"type": "callout", "text": "DANGER: Isolate the 48 V system."},
    )
    result = extract_article(source, title="Installation")
    alerts = result["safety_and_alerts"]
    assert [alert["severity"] for alert in alerts] == ["warning", "danger"]
    assert all(alert["scope"] == "installation" for alert in alerts)
    assert "High voltage" in alerts[0]["text"] and "battery 2" in alerts[0]["text"]
    assert "48 V" in alerts[1]["text"]


def test_service_keyword_tail_and_legal_notice_exclusion_is_narrow():
    source = document("Check the sensor.", "Additional SI Keywords",
                      "vehicle electronic mirror auto heated red bracket control")
    assert service_blocks(source) == source["blocks"][:1]
    source["blocks"][-1]["text"] = "Measure the input at connector X1 with the engine running"
    assert service_blocks(source) == source["blocks"]


def test_a_header_in_a_paragraph_cannot_move_an_explicit_step_into_a_tool_list():
    source = document("Special tools", "J-35616 Test probe", {"type": "step", "text": "Use J-35616."})
    result = extract_article(source, title="Wire replacement")
    assert len(result["tools_and_materials"]["special_tools"]) == 1
    assert result["service_procedures"][0]["steps"][0]["tool_refs"] == ["J-35616"]


@pytest.mark.parametrize(("kind", "key"), [
    ("diagnostic", "diagnostic_workflows"), ("procedure", "service_procedures"),
    ("specification", "service_procedures"), ("maintenance", "service_procedures"),
])
def test_unnumbered_instructions_keep_original_classification_after_rewrite(kind, key):
    source = document("Check the cable for wear.")
    draft = document("Examine the cable for signs of abrasion.")
    result = extract_article(draft, title="Cable", kind=kind, source_document=source)
    assert result[key][0]["steps"][0]["action"] == draft["blocks"][0]["text"]
    assert not result["system_theory"]
