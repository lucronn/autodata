import json
import os
import unittest
from unittest.mock import patch

from autodata_ingestion.model_tasks import (
    configured_source_extractor,
    model_feature_enabled,
    TerraSourceExtractor,
    TerraVehicleAdjudicator,
    PROCEDURE_COMPOSITION_SCHEMA,
)
from autodata_ingestion.openai_terra import OpenAITerraClient
from autodata_ingestion.source_adapters import SourceResource
from autodata_ingestion.vehicle_identity import canonicalize_vehicle_observation


class FakeResponse:
    def __init__(self, payload):
        message = {"content": json.dumps(payload)}
        self.payload = json.dumps({"choices": [{"finish_reason": "stop", "message": message}]}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, size=-1):
        return self.payload if size < 0 else self.payload[:size]


class TerraTaskTests(unittest.TestCase):
    def test_procedure_schema_requires_provenance_and_structured_warnings(self):
        step_schema = PROCEDURE_COMPOSITION_SCHEMA["properties"]["steps"]["items"]
        warning_schema = PROCEDURE_COMPOSITION_SCHEMA["properties"]["warnings"]["items"]

        self.assertIn("operation_id", step_schema["required"])
        self.assertEqual(step_schema["additionalProperties"], False)
        self.assertEqual(warning_schema["additionalProperties"], False)
        self.assertEqual(
            warning_schema["required"],
            ["warning_id", "message", "source_article_ids", "evidence_ids", "requires_review"],
        )

    def test_source_extractor_returns_validated_typed_candidates(self):
        class FakeClient:
            def complete_json(self, prompt):
                self.prompt = prompt
                return {
                    "candidates": [
                        {
                            "kind": "article",
                            "key": "article:TSB-42:llm",
                            "locator": "body.records[0]",
                            "data": {
                                "id": "TSB-42",
                                "title": "Brake connector bulletin",
                                "body": "Inspect the brake connector.",
                            },
                        }
                    ]
                }

        resource = SourceResource.from_bytes(
            "provider://source/unknown.json",
            "source-v1",
            b'{"body":{"providerSpecificArticle":{"headline":"Brake connector bulletin"}}}',
            "application/json",
        )
        client = FakeClient()

        candidates = TerraSourceExtractor(client).extract(resource)

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].kind, "article")
        self.assertEqual(candidates[0].data["id"], "TSB-42")
        self.assertIn("provider://source/unknown.json", client.prompt)

    def test_source_extractor_rejects_non_object_model_output(self):
        class FakeClient:
            def complete_json(self, prompt):
                return []

        resource = SourceResource.from_bytes(
            "provider://source/unknown.json",
            "source-v1",
            b"{}",
            "application/json",
        )

        with self.assertRaisesRegex(ValueError, "response must be a JSON object"):
            TerraSourceExtractor(FakeClient()).extract(resource)

    def test_source_extractor_rejects_non_string_candidate_kind(self):
        class FakeClient:
            def complete_json(self, prompt):
                return {"candidates": [{"kind": ["article"], "locator": "body", "data": {}}]}

        resource = SourceResource.from_bytes(
            "provider://source/unknown.json",
            "source-v1",
            b"{}",
            "application/json",
        )

        with self.assertRaisesRegex(ValueError, "unsupported kind"):
            TerraSourceExtractor(FakeClient()).extract(resource)

    def test_source_extractor_rejects_missing_kind_specific_fields(self):
        class FakeClient:
            def complete_json(self, prompt):
                return {"candidates": [{"kind": "document", "locator": "body", "data": {}}]}

        resource = SourceResource.from_bytes(
            "provider://source/unknown.json",
            "source-v1",
            b"{}",
            "application/json",
        )

        with self.assertRaisesRegex(ValueError, "document requires documentId"):
            TerraSourceExtractor(FakeClient()).extract(resource)

    def test_source_extractor_rejects_invalid_vehicle_identity_values(self):
        class FakeClient:
            def complete_json(self, prompt):
                return {
                    "candidates": [
                        {
                            "kind": "vehicle_identity",
                            "locator": "body.vehicle",
                            "data": {"year": "unknown", "make": "Chevrolet", "model": "Silverado 1500"},
                        }
                    ]
                }

        resource = SourceResource.from_bytes(
            "provider://source/unknown.json",
            "source-v1",
            b"{}",
            "application/json",
        )

        with self.assertRaisesRegex(ValueError, "invalid vehicle identity"):
            TerraSourceExtractor(FakeClient()).extract(resource)

    def test_extraction_requires_openai_even_with_existing_feature_flags(self):
        with patch.dict(os.environ, {"INCEPTION_API_KEY": "legacy", "AUTODATA_MERCURY2_EXTRACTION_ENABLED": "1"}, clear=True):
            extractor, error = configured_source_extractor()
            self.assertIsNone(extractor)
            self.assertIn("OPENAI_API_KEY", error)
            os.environ["OPENAI_API_KEY"] = "test-key"
            extractor, error = configured_source_extractor()
            self.assertIsNone(error)
            self.assertIsInstance(extractor._client, OpenAITerraClient)
            self.assertEqual(extractor._client._model, "gpt-6.1-terra")
            os.environ["AUTODATA_OPENAI_EXTRACTION_ENABLED"] = "0"
            self.assertEqual(configured_source_extractor(), (None, None))

    def test_terra_extracts_only_validated_candidates_and_honors_limits(self):
        env = {
            "OPENAI_API_KEY": "test-key", "AUTODATA_OPENAI_EXTRACTION_ENABLED": "1",
            "AUTODATA_OPENAI_EXTRACTION_MAX_INPUT_BYTES": "2",
            "AUTODATA_OPENAI_EXTRACTION_MAX_CANDIDATES": "1",
        }
        with patch.dict(os.environ, env, clear=True):
            extractor, error = configured_source_extractor()
        self.assertIsNone(error)
        resource = SourceResource.from_bytes("fixture:body", "v1", b"{}", "application/json")
        example = {"kind": "article", "data": {"id": "42", "title": "Seal"}, "locator": "body"}
        seen = []

        def transport(request, timeout):
            seen.append(request)
            self.assertEqual(request.full_url, "https://api.openai.com/v1/chat/completions")
            self.assertEqual(json.loads(request.data)["model"], "gpt-6.1-terra")
            return FakeResponse({"candidates": [example] * len(seen)})

        extractor._client._transport = transport
        [candidate] = extractor.extract(resource)
        self.assertEqual(candidate.data, example["data"])
        self.assertTrue(candidate.key.startswith("mercury2:article:"))
        with self.assertRaisesRegex(ValueError, "too many candidates"):
            extractor.extract(resource)
        with self.assertRaisesRegex(ValueError, "input exceeds"):
            extractor.extract(SourceResource.from_bytes("fixture:body", "v2", b"400", "application/json"))
        self.assertEqual(len(seen), 2)

    def test_composition_switch_migrates_independently_from_job_plans(self):
        with patch.dict(os.environ, {"AUTODATA_MERCURY2_JOB_PLANS_ENABLED": "1"}, clear=True):
            self.assertTrue(model_feature_enabled("PROCEDURE_COMPOSITION"))
            os.environ["AUTODATA_OPENAI_PROCEDURE_COMPOSITION_ENABLED"] = "0"
            self.assertFalse(model_feature_enabled("PROCEDURE_COMPOSITION"))
            self.assertTrue(model_feature_enabled("JOB_PLANS"))

    def test_adjudicator_accepts_only_a_supplied_high_confidence_candidate(self):
        def transport(_request, timeout):
            return FakeResponse({"selected_candidate_key": "chevrolet-silverado-1500-1999-us-drivetrain-2wd-engine-5-3l", "confidence": 0.99})

        client = OpenAITerraClient(api_key="test-key", transport=transport)
        observation = canonicalize_vehicle_observation({"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US", "engine": "5.3L"})
        result = TerraVehicleAdjudicator(client).adjudicate(
            observation,
            [
                {"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US", "engine": "5.3L", "drivetrain": "2WD"},
                {"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US", "engine": "5.3L", "drivetrain": "4WD"},
            ],
        )
        self.assertEqual(result.status, "matched")
        self.assertEqual(result.selected_candidate_key, "chevrolet-silverado-1500-1999-us-drivetrain-2wd-engine-5-3l")

    def test_invalid_model_output_stays_in_review(self):
        def invalid_transport(_request, timeout):
            return FakeResponse({"selected_candidate_key": "not-a-candidate", "confidence": 1.0})

        client = OpenAITerraClient(api_key="test-key", transport=invalid_transport)
        observation = canonicalize_vehicle_observation({"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US"})
        result = TerraVehicleAdjudicator(client).adjudicate(
            observation,
            [
                {"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US", "drivetrain": "2WD"},
                {"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US", "drivetrain": "4WD"},
            ],
        )
        self.assertEqual(result.status, "needs_review")
        self.assertEqual(result.reason, "terra_invalid_candidate")

    def test_procedure_schema_is_exposed_for_constrained_composition(self):
        from autodata_ingestion.model_tasks import PROCEDURE_COMPOSITION_SCHEMA

        self.assertEqual(PROCEDURE_COMPOSITION_SCHEMA["type"], "object")
        self.assertIn("steps", PROCEDURE_COMPOSITION_SCHEMA["required"])
        self.assertEqual(
            PROCEDURE_COMPOSITION_SCHEMA["properties"]["steps"]["items"]["properties"]["category"]["enum"],
            ["required", "recommended"],
        )

    def test_procedure_prompt_carries_structured_evidence_context(self):
        from autodata_ingestion.model_tasks import compose_procedure_draft

        class FakeClient:
            def complete_json(self, prompt):
                self.prompt = prompt
                return {"title": "Service", "steps": [], "warnings": []}

        client = FakeClient()
        compose_procedure_draft(
            client,
            vehicle={"year": 1999, "make": "Chevrolet", "model": "Silverado 1500"},
            quote={"labor": {"operations": []}, "procedure": {"warnings": []}},
            articles=[{
                "article_id": "article-1",
                "evidence": [{
                    "evidence_id": "evidence-1",
                    "excerpt": "Use the specified tool.",
                    "locator": "body.steps[1]",
                    "source_uri": "https://source.test/article.html",
                    "source_watermark": "source-v2",
                }],
            }],
        )

        payload = json.loads(client.prompt)
        self.assertEqual(payload["articles"][0]["evidence"][0]["excerpt"], "Use the specified tool.")
        self.assertEqual(payload["articles"][0]["evidence"][0]["locator"], "body.steps[1]")
        self.assertEqual(payload["articles"][0]["evidence"][0]["source_uri"], "https://source.test/article.html")
        self.assertEqual(payload["articles"][0]["evidence"][0]["source_watermark"], "source-v2")


if __name__ == "__main__":
    unittest.main()
