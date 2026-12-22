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
    "12 Ah", "20 kWh", "35 thou", "1 ms", "5V", "~12 V", "90°", "-40°C", "2.5 kΩ", "0.04 MPa", "± 0.1 mm", "8 ft-lb", "0.5 L",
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


def first_draft_fields(source, *, kind=None):
    record = captured(source)
    record.context.descriptor["kind"] = kind
    binding = gate.prepare_extraction(record, source)
    assert binding
    prompt = json.loads(auto.build_auto_prompt(source, context={}, include_unique_tokens=True))
    assert prompt["slots"]
    return gate.immutable_prose_fields(source, universal_extraction=binding, prompt_slots=prompt["slots"])


def test_first_draft_checks_retained_prose_and_protected_callouts_per_reader_field():
    from test_procedure_rewrite_full import document as ordered

    source = ordered("The pump runs at 12 V.", "The regulator opens at 20 psi.",
                     "Wait for the pump to cool.", "Remove the cover.")
    source["blocks"][2].update(type="callout", label="WARNING")
    before = deepcopy(source)
    assert first_draft_fields(source, kind="theory") == [
        "safety_and_alerts/0/text", "system_theory/0/points/0", "system_theory/0/points/1",
    ]
    assert source == before


def test_first_draft_skips_mixed_fields_summaries_and_unscored_values():
    from test_procedure_rewrite_full import document as ordered

    bulletin = ordered("Customer concern", "The pump runs at 12 V.", "The vehicle hesitates.")
    assert first_draft_fields(bulletin, kind="tsb") == []
    assert first_draft_fields(ordered("Summary", "The pump runs at 12 V.")) == []
    assert first_draft_fields(ordered("Nut torque: 24 N·m.", "Screw torque: 10 N·m.")) == []
    source = ordered("Remove the cover.", "12 V")
    source["blocks"][1].update(type="callout", label="CAUTION")
    assert first_draft_fields(source) == []
    source["blocks"][0]["text"] = "Removal"
    source["blocks"][1]["text"] = "Wait for the pump to cool."
    assert first_draft_fields(source) == []  # The editable heading is folded into this alert.


def test_single_use_parts_are_exact_and_only_their_instruction_is_scored():
    labels = ["Fixture Mount Bolt[3x]", "Return Line Filter"]
    source = document("Single Use Fasteners and Components", {"type": "unordered_list", "items": labels},
                      "Check the filter.")
    draft = deepcopy(source)
    draft["blocks"][0]["text"] = auto.SINGLE_USE_PARTS_TEXT
    draft["blocks"][2]["text"] = "Inspect the filter."
    record = captured(source)
    binding = gate.prepare_extraction(record, source)
    checkpoint = {"universal_extraction": binding}
    payload, scores = gate.reader_projection(checkpoint, source, draft, "rev")
    article = payload["universal_article"]["article"]
    assert article["tools_and_materials"]["one_time_use_parts"] == labels
    assert article["system_theory"][0]["points"] == [auto.SINGLE_USE_PARTS_TEXT]
    assert scores == {"system_theory/0/points/0": (3, 3), "service_procedures/0/steps/0/action": (1, 1)}
    assert gate.prepare_extraction(record, source, binding) == binding

    # A retained job must reopen with its historical extraction hash and field paths.
    legacy = deepcopy(binding)
    del legacy["metadata"]["single_use_lists"]
    legacy["extraction_hash"] = "300bc9fc6dba196244849b9cd3cf08bfaab4481320aa794271b3719e27a6e474"
    prior = {"universal_extraction": legacy}
    observed = {"source_document": source,
                "captured_context": {"descriptor": record.context.descriptor, "vehicle": record.vehicle}}
    assert gate.prepare_extraction(record, source, legacy) == legacy
    assert gate.verified_extraction(prior, observed, source) == legacy
    assert gate.verified_extraction(checkpoint, observed, source) == binding
    _, old_scores = gate.reader_projection(prior, source, draft, "rev")
    assert old_scores["system_theory/0/points/1"] == old_scores["system_theory/0/points/2"] == (0, 1)

    for changed in ("Fixture Mount Bolt[4x]", "Another Bolt[3x]"):
        draft["blocks"][1]["items"][0] = changed
        with pytest.raises(ValueError, match="ARTICLE_EXTRACTION_PROSE_MISMATCH"):
            gate.reader_projection(checkpoint, source, draft, "rev")


def test_single_use_heading_does_not_exempt_an_instruction_in_the_list():
    source = document("Single Use Fasteners and Components", {
        "type": "unordered_list", "items": ["Fixture Mount Bolt[3x]", "Replace the filter."],
    })
    binding = gate.prepare_extraction(captured(source), source)
    payload, scores = gate.reader_projection({"universal_extraction": binding}, source, source, "rev")
    assert not payload["universal_article"]["article"]["tools_and_materials"]["one_time_use_parts"]
    assert any(new == 0 for path, (new, _) in scores.items() if path.endswith("/action"))


def test_first_draft_requires_positive_retention_and_a_bound_extraction():
    from test_procedure_rewrite_full import document as ordered

    source = ordered("Inspect the seal for cracks.")
    binding = gate.prepare_extraction(captured(source), source)
    slot = {"path": "/blocks/0/text", "required_action": "retain"}
    assert gate.immutable_prose_fields(source, universal_extraction=None, prompt_slots=[slot]) == []
    for change in ({"required_action": "rewrite_or_retain"}, {"required_action": "rewrite"},
                   {"required_action": "rewrite", "required_text": "Check for cracks in the seal."}):
        assert gate.immutable_prose_fields(source, universal_extraction=binding, prompt_slots=[{**slot, **change}]) == []
    binding["extraction_hash"] = "0" * 64
    with pytest.raises(ValueError, match="ARTICLE_EXTRACTION_BINDING_MISMATCH"):
        gate.immutable_prose_fields(source, universal_extraction=binding, prompt_slots=[slot])
    source["blocks"][0].update(type="callout", label="WARNING")
    binding = gate.prepare_extraction(captured(source), source)
    rewrite = {**slot, "required_action": "rewrite"}
    assert gate.immutable_prose_fields(source, universal_extraction=binding, prompt_slots=[rewrite]) == []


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


def test_extraction_tracks_exact_reader_fields_across_filtered_blocks_and_identical_list_text():
    doc = document(
        "Follow normal SI diagnostics.", heading("Special tools"), "J-35616 Test probe",
        heading("Removal"), "Caution: Wait until the pump cools.",
        {"type": "ordered_list", "start": 3, "items": ["Inspect the seal for cracks.",
                                                      {"number": 7, "text": "Inspect the seal for cracks."}]},
    )
    draft = deepcopy(doc)
    draft["blocks"][5]["items"][0] = "Check for cracks in the seal."
    origins = {}
    checkpoint = {"universal_extraction": gate.prepare_extraction(captured(doc), doc)}
    _, scores = gate.reader_projection(checkpoint, doc, draft, "fixture", origins=origins)
    assert origins == {
        "safety_and_alerts/0/text": {"/blocks/4/text"},
        "service_procedures/0/steps/0/action": {"/blocks/5/items/0"},
        "service_procedures/0/steps/1/action": {"/blocks/5/items/1/text"},
    }
    assert scores["service_procedures/0/steps/0/action"] == (3, 3)
    assert scores["service_procedures/0/steps/1/action"] == (0, 3)


def test_bulletin_origins_keep_joined_fields_and_nested_part_description_cells():
    doc = document(
        heading("Customer concern"), "A rattle occurs.", "The driver hears noise during turns.",
        heading("Cause"), "The bracket is loose.",
        {"type": "table", "rows": [["Old part number", "Description"], {"cells": [
            "ABC123", {"blocks": [{"type": "paragraph", "text": "Original bracket for the housing."}]},
        ]}]},
    )
    record = captured(doc)
    record.context.descriptor["kind"] = "tsb"
    origins = {}
    checkpoint = {"universal_extraction": gate.prepare_extraction(record, doc)}
    gate.reader_projection(checkpoint, doc, doc, "fixture", origins=origins)
    assert origins == {
        "tsb_context/customer_concern": {"/blocks/1/text", "/blocks/2/text"},
        "tsb_context/root_cause": {"/blocks/4/text"},
        "tsb_context/affected_parts/0/description": {"/blocks/5/rows/1/cells/1/blocks/0/text"},
    }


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


def test_followup_cannot_downgrade_structured_wording_to_a_pooled_score(monkeypatch):
    from unittest.mock import Mock
    from uuid import uuid4

    from autodata_ingestion import held_rewrite as held

    doc = document("Disconnect the controller.")
    binding = gate.prepare_extraction(captured(doc), doc)
    marker = {"prior_job_id": str(uuid4()), "prior_generation": 1, "source_hash": "source",
              "extraction_digest": held.digest_json(binding)}
    prior = {"checkpoint": {"universal_extraction": binding}}
    checkpoint = {"source_bound_rewrite": marker, "normalized_hash": "source", **prior["checkpoint"]}
    job = {"checkpoint": checkpoint, "rewrite_profile_version": held.HELD_REWRITE_PROFILE,
           "transformation_key": "v1", "request_generation": 2, "max_attempts": 1}
    cur = Mock()
    cur.execute.return_value.fetchone.return_value = prior
    monkeypatch.setattr(held, "_binding", lambda *args: (marker, "v1"))
    assert held._verify_held_binding(cur, job, {}) == prior
    del checkpoint["universal_extraction"]
    with pytest.raises(ValueError, match="^HELD_REWRITE_STALE$"):
        held._verify_held_binding(cur, job, {})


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


@pytest.mark.parametrize(("label", "remaining"), [
    ("Battery capacity 12 Ah.", "Battery capacity 12."),
    ("Terminal clearance 35 thou.", "Terminal clearance 35."),
    ("Used on 2018 vehicles.", "Used on vehicles."),
    ("Use terminal X12.", "Use terminal."),
    ("Verify DTC U0100.", "Verify DTC."),
])
def test_metadata_cannot_replace_missing_service_values(label, remaining):
    source = captured(document(label))
    source.context.descriptor.update(title="U0100 diagnostic for X12", component="Terminal X12")
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_VALUE_MISMATCH$"):
        gate.prepare_extraction(source, document(remaining))


def test_identical_image_label_aliases_count_once_per_figure():
    image = {"type": "image", "caption": "Figure 2", "alt": "Figure 2", "status": "available"}
    doc = document("Inspect the switch.", image, image)
    result = gate.checked_extraction(doc, metadata={"title": "Switch inspection"})
    assert [item["caption"] for item in result["media"]] == ["Figure 2", "Figure 2"]
    shortened = deepcopy(doc)
    shortened["blocks"].pop()
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_VALUE_MISMATCH$"):
        gate.prepare_extraction(captured(doc), shortened)


def test_generated_summary_and_vehicle_do_not_cover_a_missing_body_year(monkeypatch):
    source = document({"type": "step", "text": "Use the 2018 connector."})
    draft = deepcopy(source)
    draft["blocks"].insert(0, {"type": "paragraph", "block_id": "full-prose:introduction:test",
                               "text": "This service applies to 2018 vehicles."})
    extract = gate.extract_article

    def incomplete(doc, **kwargs):
        result = extract(doc, **kwargs)
        result["service_procedures"][0]["steps"][0]["action"] = "Use the connector."
        return result

    monkeypatch.setattr(gate, "extract_article", incomplete)
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_VALUE_MISMATCH$"):
        gate.checked_extraction(source, candidate=draft, metadata={"title": "2018 connector", "context": {"year": 2018}})


def test_authored_applicability_and_heading_numbers_are_service_evidence():
    doc = document(heading("Connector X12"), "Years: 2018", {"type": "step", "text": "Clean the terminals."})
    result = gate.checked_extraction(doc, metadata={"title": "Connector X12", "context": {"year": 2022}})
    assert result["applicability"]["years"] == "2018"


def test_server_copied_heading_is_neither_a_generated_summary_nor_wording_credit():
    from autodata_ingestion.article_document import build_ordered_document

    source = build_ordered_document({"article_id": "fixture", "evidence_ids": ["synthetic"]}, [
        {"kind": "heading", "text": "Cover bolt tightening torques"},
        {"kind": "table", "columns": ["Fastener", "Torque"], "rows": [["Cover bolt", "75 N m"]]},
    ])
    checkpoint = {"universal_extraction": gate.prepare_extraction(captured(source), source)}
    candidate, _ = auto.build_source_preserving_candidate(source)
    original = deepcopy(candidate)
    record, scores = gate.reader_projection(checkpoint, source, candidate, "rev")
    assert record["universal_article"]["article"]["summary"] is None
    assert scores == {} and candidate == original
    candidate["blocks"][0]["text"] = "Fabricated summary."
    with pytest.raises(ValueError, match="^ARTICLE_EXTRACTION_PROSE_MISMATCH$"):
        gate.reader_projection(checkpoint, source, candidate, "rev")
