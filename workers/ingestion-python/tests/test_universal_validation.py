"""Extraction and publication checks use synthetic service information only."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from autodata_ingestion import procedure_rewrite_auto as auto
from autodata_ingestion import universal_validation as gate
from autodata_ingestion import workshop_quality as quality
from test_universal_article import document, heading


def captured(doc):
    return SimpleNamespace(
        context=SimpleNamespace(descriptor={"title": "Module replacement", "category": "Electrical"}),
        source_document=doc, vehicle={"model_year": 2018, "make": "Example", "model": "Car", "region": "US"},
    )


@pytest.mark.parametrize("token", [
    "U0100", "P0123-42", "J-35616", "GR8", "12345678AB", "12.2 in", "310 mm", "25 lb ft", "34 N m",
    "1 ms", "5V", "~12 V", "90°", "-40°C", "2.5 kΩ", "0.04 MPa", "± 0.1 mm", "8 ft-lb", "0.5 L",
])
def test_literal_measurements_remain_whole(token):
    assert gate.technical_values([f"Inspect {token}."]) == {token: 1}


def test_missing_repeated_measurement_or_unit_retries_once_before_rejection(monkeypatch):
    source = document({"type": "step", "text": "Test at 12 V."}, {"type": "step", "text": "Repeat at 12 V."})
    original = deepcopy(source)
    calls = []
    extract = gate.extract_article

    def broken(doc, **kwargs):
        calls.append(kwargs["conservative"])
        result = extract(doc, **kwargs)
        result["service_procedures"][0]["steps"][1]["action"] = "Repeat at 12."
        return result

    monkeypatch.setattr(gate, "extract_article", broken)
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_VALUE_MISMATCH$"):
        gate.prepare_extraction(captured(source), source)
    assert calls == [False, True] and source == original


def test_raw_capture_value_cannot_disappear_during_normalization():
    normalized = document("Switch the ignition off.")
    raw = document("Switch the ignition off.", "Hold for 10 s.")
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_VALUE_MISMATCH$"):
        gate.prepare_extraction(captured(raw), normalized)


def test_conservative_pass_can_recover_caption_numbers_and_reopen_the_same_binding():
    source = document("Follow the circuit.", {
        "type": "image", "status": "available", "caption": "Harness", "alt": "Connector X9",
    })
    binding = gate.prepare_extraction(captured(source), source)
    draft = deepcopy(source)
    draft["blocks"][0]["text"] = "Trace this wiring."
    payload, scores = gate.reader_projection({"universal_extraction": binding}, source, draft, "rev")
    result = payload["universal_article"]
    assert result["revision_id"] == "rev"
    assert "X9" in result["article"]["media"][0]["caption"]
    assert result["article"]["applicability"]["years"] == "2018"
    assert scores and all(n == count for n, count in scores.values())
    binding["extraction_hash"] = "0" * 64
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_BINDING_MISMATCH$"):
        gate.reader_projection({"universal_extraction": binding}, source, draft, "rev")


def test_field_gate_rejects_one_copied_step_despite_a_passing_average():
    source = document(*[{"type": "step", "text": "Remove the cover."} for _ in range(12)])
    draft = deepcopy(source)
    for block in draft["blocks"][1:]:
        block["text"] = "Take off the lid."
    binding = gate.prepare_extraction(captured(source), source)
    _, scores = gate.reader_projection({"universal_extraction": binding}, source, draft, "rev")
    with pytest.raises(quality.QualityHold, match=quality.WORDING_LOW) as caught:
        quality.require_workshop_revision(source, draft, "rev", field_scores=scores)
    score = caught.value.report
    assert score["new_phrases"] * 100 >= 90 * score["phrases"]
    assert score["below_minimum"] and score["fields_below_minimum"] == ["service_procedures/0/steps/0/action"]
    assert "cover" not in json.dumps(score)


def test_alert_summary_theory_diagnosis_and_bulletin_have_separate_scores():
    source = {
        "summary": "Verify current network operation.",
        "safety_and_alerts": [{"text": "Disconnect the supply before opening the enclosure."}],
        "system_theory": [{"points": ["The controller polls each device."]}],
        "diagnostic_workflows": [{"steps": [{"action": "Check circuit voltage at 12 V."}]}],
        "tsb_context": {"customer_concern": "The indicator stays on.", "root_cause": "The connection is loose."},
        "identifiers": {"dtcs": ["P0123"]}, "tools_and_materials": {"standard_tools": ["A precision voltmeter"]},
        "specifications": {"torque": [{"value": "34 N m", "notes": "Do not reuse the fastener."}]},
    }
    scores = gate.field_wording(source, deepcopy(source))
    assert set(scores) == {"summary", "safety_and_alerts/0/text", "system_theory/0/points/0",
                           "diagnostic_workflows/0/steps/0/action", "tsb_context/customer_concern", "tsb_context/root_cause"}
    assert all(changed == 0 < total for changed, total in scores.values())
    altered = deepcopy(source)
    altered["diagnostic_workflows"][0]["steps"][0]["action"] = "At 10 V, test the circuit voltage."
    with pytest.raises(ValueError, match="ARTICLE_EXTRACTION_VALUE_MISMATCH"):
        gate.field_wording(source, altered)


def test_new_summary_checked_against_source_without_granting_credit_to_other_fields():
    source = {"system_theory": [{"points": ["The controller polls each device."]}]}
    draft = {"summary": "The controller polls each device.", "system_theory": [{"points": ["Every node is queried."]}]}
    assert gate.field_wording(source, draft)["summary"] == (0, 3)


def test_real_specification_table_needs_no_artificial_rewrite():
    source = document(heading("Specifications"), {
        "type": "table", "columns": ["Fastener", "Torque"], "rows": [["Caliper bolt", "25 lb ft (34 N m)"]],
    })
    binding = gate.prepare_extraction(captured(source), source)
    payload, scores = gate.reader_projection({"universal_extraction": binding}, source, source, "rev")
    assert payload["universal_article"]["article"]["specifications"]["torque"][0]["value"] == "25 lb ft (34 N m)"
    assert scores == {}
    report = quality.require_workshop_revision(source, source, "rev", field_scores=scores)
    assert report["phrases"] == 0 and not report["below_minimum"]


def test_admin_dates_ignored_but_a_service_limit_cannot_be_invented_or_dropped():
    source = document("Follow normal SI diagnostics.", heading("Revision history"),
                      {"type": "table", "columns": ["Revision", "Date"], "rows": [["12", "2025-09-30"]]},
                      "Disconnect the battery for 10 s.")
    result = gate.checked_extraction(source, metadata={"title": "Battery isolation"})
    assert gate.technical_values(gate._article_text(result)) == {"10 s": 1}
    assert gate.reader_projection({}, source, source, "rev") == ({}, None)


def test_new_and_archived_prompt_signatures_are_replayable():
    from test_procedure_rewrite_full import document as ordered
    source = ordered("Disconnect the controller from the harness.")
    options = dict(context={}, profile_version=auto.PROFILE, include_unique_tokens=True)
    base = auto._base_auto_prompt(source, **options)
    old = auto._workshop_prompt(base, component_actions=True, phrase_guidance=True, diagnostic_source=source,
                                coolant_conditions=True, complete_passages=True)
    current = auto.build_auto_prompt(source, **options)
    assert old != current and "EACH editable prose field" in current
    assert "follow normal SI diagnostics" in current
    for prompt in (old, current):
        assert auto._auto_prompt_version(source, context={}, prompt_hash=sha256(prompt.encode()).hexdigest()) == (
            json.loads(prompt)["prompt_version"]
        )
