import importlib
import importlib.util
import json
import sys
from pathlib import Path


ROOT = Path(__file__).parents[3]
sys.path.insert(0, str(ROOT / "packages/contracts/python"))
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))


RAV4_2WD = {
    "vehicle_id": "rav4-2wd",
    "year": 1997,
    "make": "Toyota",
    "model": "RAV4",
    "drivetrain": "2WD",
    "confidence": 0.81,
}
RAV4_4WD = {
    "vehicle_id": "rav4-4wd",
    "year": 1997,
    "make": "Toyota",
    "model": "RAV4",
    "drivetrain": "4WD",
    "confidence": 0.92,
}


def _module():
    spec = importlib.util.find_spec("autodata_ingestion.chat_intent")
    assert spec is not None, "chat intent module must exist"
    return importlib.import_module("autodata_ingestion.chat_intent")


def test_interprets_structured_brake_line_replacement_procedure_and_quote():
    module = _module()

    result = module.interpret_chat_message(
        "97 Toyota RAV4 brake line replacement procedure, and quote",
        (RAV4_2WD,),
    )

    assert result.vehicle_observation["year"] == 1997
    assert result.vehicle_observation["make"] == "Toyota"
    assert result.vehicle_observation["model"] == "RAV4"
    assert result.requested_operations == (
        {
            "operation_id": "replace-brake-line",
            "action": "replace",
            "component": "brake_line",
            "status": "matched",
            "source": "deterministic",
        },
    )
    assert result.quote_requested is True
    assert result.procedure_requested is True
    assert result.clarification is None


def test_ignores_grammatical_vehicle_introducer_before_canonical_identity():
    module = _module()

    result = module.interpret_chat_message(
        "oil pump, water pump, timing belt, and power steering pump replacement "
        "for a 1999 Chevrolet Silverado 1500 2WD 5.3L",
        (
            {
                "vehicle_id": "silverado-1999-2wd-53",
                "year": 1999,
                "make": "Chevrolet",
                "model": "Silverado 1500",
                "drivetrain": "2WD",
                "engine_displacement_l": 5.3,
                "confidence": 0.99,
            },
        ),
    )

    assert result.vehicle_observation["status"] == "matched"
    assert result.vehicle_observation["make"] == "Chevrolet"
    assert result.vehicle_observation["model"] == "Silverado 1500"
    assert result.vehicle_observation["drivetrain"] == "2WD"
    assert result.vehicle_observation["engine_displacement_l"] == 5.3


def test_normalizes_component_and_operation_spelling_variants():
    module = _module()

    result = module.interpret_chat_message(
        "1997 toyota rav-4 need a brakeline replacment",
        (RAV4_2WD,),
    )

    assert result.requested_operations == (
        {
            "operation_id": "replace-brake-line",
            "action": "replace",
            "component": "brake_line",
            "status": "matched",
            "source": "deterministic",
        },
    )


def test_extracts_engine_and_drivetrain_natural_language_aliases():
    module = _module()

    result = module.interpret_chat_message(
        "1997 Toyota RAV-4 2.5 liter 4-wheel drive brake line replacement",
        (),
    )

    assert result.vehicle_observation["model"] == "RAV4"
    assert result.vehicle_observation["engine_displacement_l"] == 2.5
    assert result.vehicle_observation["drivetrain"] == "4WD"


def test_extracts_door_body_style_without_polluting_model_name():
    module = _module()

    result = module.interpret_chat_message(
        "1997 Toyota RAV4 2-door 2WD oil pump replacement",
        ({**RAV4_2WD, "body_style": "2-door"},),
    )

    assert result.vehicle_observation["model"] == "RAV4"
    assert result.vehicle_observation["body_style"] == "2-door"
    assert result.vehicle_observation["status"] == "matched"


def test_extracts_directional_brake_modifier_without_polluting_model_name():
    module = _module()
    candidate = {
        "vehicle_id": "civic-lx-sedan",
        "year": 2002,
        "make": "Honda",
        "model": "Civic LX Sedan",
        "confidence": 1.0,
    }

    result = module.interpret_chat_message(
        "2002 Honda Civic LX Sedan front brake caliper replacement", (candidate,)
    )

    assert result.vehicle_observation["model"] == "Civic Lx Sedan"
    assert result.vehicle_observation["status"] == "matched"


def test_extracts_engine_qualifier_without_polluting_model_name():
    module = _module()
    candidate = {
        "vehicle_id": "forester-sohc",
        "year": 2010,
        "make": "Subaru",
        "model": "Forester",
        "engine_displacement_l": 2.5,
        "confidence": 1.0,
    }

    result = module.interpret_chat_message(
        "2010 Subaru Forester 2.5L SOHC water pump replacement", (candidate,)
    )

    assert result.vehicle_observation["model"] == "Forester"
    assert result.vehicle_observation["status"] == "matched"


def test_provider_selection_label_keeps_engine_variant_distinction():
    module = _module()
    candidates = (
        {
            "vehicle_id": "forester-sohc",
            "candidate_key": "autoapitwo:51204",
            "autoapitwo_vehicle_id": "51204",
            "year": 2010,
            "make": "Subaru",
            "model": "Forester",
            "engine_displacement_l": 2.5,
            "label": "2010 Subaru Forester F4-2.5L SOHC",
            "confidence": 1.0,
        },
        {
            "vehicle_id": "forester-turbo",
            "candidate_key": "autoapitwo:51205",
            "autoapitwo_vehicle_id": "51205",
            "year": 2010,
            "make": "Subaru",
            "model": "Forester",
            "engine_displacement_l": 2.5,
            "label": "2010 Subaru Forester F4-2.5L DOHC Turbo",
            "confidence": 1.0,
        },
    )

    result = module.interpret_chat_message("2010 Subaru Forester 2.5L water pump replacement", candidates)

    assert result.vehicle_observation["status"] == "ambiguous"
    assert "SOHC" in result.vehicle_observation["candidates"][0]["label"]
    assert "DOHC Turbo" in result.vehicle_observation["candidates"][1]["label"]


def test_interprets_multiple_component_operations_in_message_order():
    module = _module()

    result = module.interpret_chat_message(
        "97 Toyota RAV4 replace the oil pump and water pump",
        (RAV4_2WD,),
    )

    assert [operation["component"] for operation in result.requested_operations] == [
        "oil_pump",
        "water_pump",
    ]
    assert [operation["operation_id"] for operation in result.requested_operations] == [
        "replace-oil-pump",
        "replace-water-pump",
    ]


def test_preserves_quote_only_and_procedure_only_requests_without_operations():
    module = _module()

    quote = module.interpret_chat_message("97 Toyota RAV4 quote", (RAV4_2WD,))
    procedure = module.interpret_chat_message("97 Toyota RAV4 procedure", (RAV4_2WD,))

    assert quote.requested_operations == ()
    assert quote.quote_requested is True
    assert quote.procedure_requested is False
    assert procedure.requested_operations == ()
    assert procedure.quote_requested is False
    assert procedure.procedure_requested is True


def test_requests_component_clarification_when_none_is_identifiable():
    module = _module()

    result = module.interpret_chat_message("97 Toyota RAV4 please help", (RAV4_2WD,))

    assert result.requested_operations == ()
    assert result.clarification == "Which component needs service?"


def test_returns_stable_vehicle_options_with_preserved_confidence_and_one_question():
    module = _module()

    result = module.interpret_chat_message("97 Toyota RAV4 brake line replacement", (RAV4_4WD, RAV4_2WD))

    assert result.vehicle_observation["status"] == "ambiguous"
    assert [option["vehicle_id"] for option in result.vehicle_observation["candidates"]] == [
        "rav4-2wd",
        "rav4-4wd",
    ]
    assert [option["confidence"] for option in result.vehicle_observation["candidates"]] == [0.81, 0.92]
    assert [option["option_number"] for option in result.vehicle_observation["candidates"]] == [1, 2]
    assert all("drive=" in option["label"] for option in result.vehicle_observation["candidates"])
    assert result.clarification == "Which RAV4 configuration should I use?"


def test_vehicle_clarification_precedes_missing_component_question():
    module = _module()

    result = module.interpret_chat_message("97 Toyota RAV4 please help", (RAV4_4WD, RAV4_2WD))

    assert result.vehicle_observation["status"] == "ambiguous"
    assert result.clarification == "Which RAV4 configuration should I use?"


def test_vehicle_without_candidates_is_not_reported_as_matched():
    module = _module()

    result = module.interpret_chat_message("97 Toyota RAV4 brake line replacement", ())

    assert result.vehicle_observation["status"] == "unmatched"
    assert result.vehicle_observation.get("selected_vehicle_id") is None
    assert result.clarification == "Which RAV4 configuration should I use?"


def test_unambiguous_vehicle_has_no_clarification():
    module = _module()

    result = module.interpret_chat_message("97 Toyota RAV4 4x4 brake line replacement", (RAV4_2WD, RAV4_4WD))

    assert result.vehicle_observation["status"] == "matched"
    assert result.vehicle_observation["selected_vehicle_id"] == "rav4-4wd"
    assert result.clarification is None


def test_terra_proposal_is_constrained_to_candidates_and_allowlisted_components():
    module = _module()

    class FakeTerra:
        def complete_json(self, prompt):
            self.prompt = json.loads(prompt)
            return {"components": ["brake_line", "made_up_component"], "selected_candidate_key": "not-a-candidate"}

    terra = FakeTerra()
    result = module.interpret_chat_message("97 Toyota RAV4 need service", (RAV4_2WD,), model_client=terra)

    assert terra.prompt["allowed_components"] == ["alternator", "battery", "brake_caliper", "brake_line", "brake_pads", "brake_rotor", "brakes", "oil_pump", "power_steering_pump", "starter", "timing_belt", "water_pump"]
    assert terra.prompt["vehicle_candidates"][0]["vehicle_id"] == "rav4-2wd"
    assert result.requested_operations[0] == {
        "operation_id": "replace-brake-line",
        "action": "replace",
        "component": "brake_line",
        "status": "needs_review",
        "source": "openai_terra_advisory",
    }
    assert result.requested_operations[1] == {
        "operation_id": "review-unknown-made-up-component",
        "action": "review",
        "component": "made_up_component",
        "status": "needs_review",
        "source": "openai_terra_advisory",
        "reason": "component_not_allowlisted",
        "raw_component": "made_up_component",
    }
    assert result.vehicle_observation["status"] == "needs_review"


def test_terra_selection_copies_canonical_candidate_identity():
    module = _module()

    class FakeTerra:
        def complete_json(self, prompt):
            return {"components": [{"component": "brake_line", "action": "replace"}], "selected_candidate_key": "rav4-4wd"}

    result = module.interpret_chat_message(
        "97 Toyota RAV4 please help",
        (RAV4_4WD,),
        mercury_client=FakeTerra(),
    )

    assert result.vehicle_observation["status"] == "matched"
    assert result.vehicle_observation["selected_vehicle_id"] == "rav4-4wd"
    assert result.vehicle_observation["drivetrain"] == "4WD"


def test_terra_cannot_override_a_matched_vehicle_with_incompatible_candidate():
    module = _module()
    incompatible = {
        "vehicle_id": "silverado-1",
        "year": 1997,
        "make": "Chevrolet",
        "model": "Silverado 1500",
    }

    class FakeTerra:
        def complete_json(self, prompt):
            return {"components": [{"component": "brake_line"}], "selected_candidate_key": "silverado-1"}

    result = module.interpret_chat_message(
        "97 Toyota RAV4 please help",
        (RAV4_2WD, incompatible),
        model_client=FakeTerra(),
    )

    assert result.vehicle_observation["selected_vehicle_id"] == "rav4-2wd"
    assert result.vehicle_observation["make"] == "Toyota"


def test_malformed_terra_response_becomes_explicit_review_operation():
    module = _module()

    class FakeTerra:
        def complete_json(self, prompt):
            return {"components": {"component": "brake_line"}}

    result = module.interpret_chat_message(
        "97 Toyota RAV4 please help",
        (RAV4_2WD,),
        model_client=FakeTerra(),
    )

    assert result.requested_operations == (
        {
            "operation_id": "review-chat-intent",
            "action": "review",
            "component": None,
            "status": "needs_review",
            "source": "openai_terra_unavailable",
            "reason": "advisory_response_unavailable_or_invalid",
        },
    )


def test_malformed_terra_component_member_is_contained_as_review():
    module = _module()

    class FakeTerra:
        def complete_json(self, prompt):
            return {"components": [None], "selected_candidate_key": None}

    result = module.interpret_chat_message(
        "97 Toyota RAV4 please help",
        (RAV4_2WD,),
        model_client=FakeTerra(),
    )

    assert result.requested_operations[0]["operation_id"] == "review-chat-intent"
    assert result.requested_operations[0]["status"] == "needs_review"


def test_unknown_terra_component_is_preserved_when_deterministic_operation_exists():
    module = _module()

    class FakeTerra:
        def complete_json(self, prompt):
            return {"components": ["mystery actuator"], "selected_candidate_key": None}

    result = module.interpret_chat_message(
        "97 Toyota RAV4 brake line replacement",
        (),
        model_client=FakeTerra(),
    )

    assert [operation["component"] for operation in result.requested_operations] == [
        "brake_line",
        "mystery actuator",
    ]


def test_action_aware_deduplication_keeps_distinct_actions_for_one_component():
    module = _module()

    result = module.interpret_chat_message(
        "97 Toyota RAV4 inspect brake line and replace brake line",
        (RAV4_2WD,),
    )

    assert [operation["operation_id"] for operation in result.requested_operations] == [
        "inspect-brake-line",
        "replace-brake-line",
    ]


def test_derives_source_and_rule_backed_support_operations_and_keeps_advisories_unknown():
    module = _module()

    result = module.derive_supporting_operations(
        ({"operation_id": "replace-brake-line", "component": "brake_line"},),
        (
            {
                "article_id": "P:brake-line",
                "supporting_operations": [
                    {"operation_id": "bleed-brakes", "action": "Bleed brakes", "classification": "required"},
                ],
            },
            {
                "article_id": "R:brake-line",
                "trusted_rules": [
                    {"operation_id": "inspect-hoses", "action": "Inspect hoses", "classification": "recommended"},
                ],
            },
            {
                "article_id": "M:brake-line",
                "model_suggestions": [
                    {"operation_id": "replace-master-cylinder", "action": "Replace master cylinder", "classification": "required"},
                ],
            },
        ),
    )

    assert result == (
        {
            "operation_id": "bleed-brakes",
            "action": "Bleed brakes",
            "category": "required",
            "basis": "source_article",
            "source_article_ids": ["P:brake-line"],
        },
        {
            "operation_id": "inspect-hoses",
            "action": "Inspect hoses",
            "category": "recommended",
            "basis": "trusted_rule",
            "source_article_ids": ["R:brake-line"],
        },
        {
            "operation_id": "replace-master-cylinder",
            "action": "Replace master cylinder",
            "category": "needs_review",
            "basis": "model_advisory",
            "source_article_ids": ["M:brake-line"],
        },
    )


def test_model_operations_cannot_become_required_by_setting_a_flag():
    module = _module()
    for field, origin in (
        ("model_suggestions", {}),
        ("supporting_operations", {"origin": "gpt-6.1-terra"}),
        ("trusted_rules", {"origin": "rule", "source": "openai_terra_advisory"}),
        ("supporting_operations", {"source": "mercury2_advisory"}),
        ("supporting_operations", {"origin": "mercury-2"}),
    ):
        operation = {"operation_id": "bleed-brakes", "required": True, **origin}
        support, = module.derive_supporting_operations((), ({field: [operation]},))
        assert support["category"] == "needs_review"
        assert support["basis"] == "model_advisory"


def test_support_operation_merge_preserves_sources_and_upgrades_advisory():
    module = _module()

    result = module.derive_supporting_operations(
        (),
        (
            {
                "article_id": "M:brake-line",
                "model_suggestions": [
                    {"operation_id": "bleed-brakes", "action": "Bleed brakes"},
                ],
            },
            {
                "article_id": "P:brake-line",
                "supporting_operations": [
                    {
                        "operation_id": "bleed-brakes",
                        "action": "Bleed brakes",
                        "classification": "required",
                        "evidence_ids": ["evidence-1"],
                    },
                ],
            },
        ),
    )

    assert result == (
        {
            "operation_id": "bleed-brakes",
            "action": "Bleed brakes",
            "category": "required",
            "basis": "source_article",
            "source_article_ids": ["M:brake-line", "P:brake-line"],
            "evidence_ids": ["evidence-1"],
        },
    )


def test_support_operation_merge_includes_article_evidence_and_source_ids():
    module = _module()

    result = module.derive_supporting_operations(
        (),
        (
            {
                "article_id": "P:brake-line",
                "evidence_ids": ["evidence-article"],
                "supporting_operations": [
                    {
                        "operation_id": "bleed-brakes",
                        "action": "Bleed brakes",
                        "source_article_ids": ["P:bleed"],
                        "evidence_ids": ["evidence-operation"],
                    },
                ],
            },
        ),
    )

    assert result[0]["source_article_ids"] == ["P:bleed", "P:brake-line"]
    assert result[0]["evidence_ids"] == ["evidence-article", "evidence-operation"]
