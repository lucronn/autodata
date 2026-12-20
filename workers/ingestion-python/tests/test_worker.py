import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from autodata_ingestion.openai_terra import OPENAI_MODEL, OpenAITerraClient  # noqa: E402
from autodata_ingestion.worker import run_once  # noqa: E402
from autodata_ingestion.source_adapters import SourceResource  # noqa: E402


class IngestionWorkerTests(unittest.TestCase):
    def test_default_worker_does_not_activate_chat_environment_requests(self):
        from autodata_ingestion.worker import run_once

        with patch.dict(
            "os.environ",
            {
                "AUTODATA_CHAT_QUERY_JSON": '{"message":"legacy chat request"}',
                "AUTODATA_CHAT_SELECTION_JSON": '{"query_id":"legacy"}',
                "AUTODATA_CHAT_WORKER_ENABLED": "1",
                "AUTODATA_SOURCE_DIRECTORY": "",
                "AUTODATA_SOURCE_URI": "",
                "AUTODATA_FAST_EVENT_JSON": "",
                "AUTODATA_ARTICLE_URI": "",
                "AUTODATA_KNOWLEDGE_REQUEST_JSON": "",
                "AUTODATA_JOB_PLAN_REQUEST_JSON": "",
                "AUTODATA_VEHICLE_LIST_JSON": "",
            },
            clear=True,
        ):
            result = run_once()

        self.assertEqual(result["status"], "idle")

    def test_labor_article_match_uses_component_when_titles_use_different_operations(self):
        from autodata_ingestion.worker import _match_labor_article_id

        procedure = {
            "article_id": "P:564294320",
            "title": "Brake Line Inspect",
            "bucket": "Maintenance Procedures",
        }
        labor_articles = [{
            "article_id": "L:23903519",
            "title": "Brake Line R&R",
            "bucket": "Labor",
        }]

        self.assertEqual(
            _match_labor_article_id(procedure, labor_articles),
            "L:23903519",
        )

    def test_title_only_catalog_requires_procedure_content_hydration(self):
        from autodata_ingestion.worker import _catalog_needs_procedure_content_hydration

        title_only = [{
            "kind": "article",
            "article": {
                "article_id": "P:brake-line",
                "title": "Brake Line Inspect",
                "component": "brake_line",
                "operations": [{
                    "operation_id": "replace-brake-line",
                    "action": "Replace brake line",
                    "duration_hours": 1.2,
                }],
                "evidence": [{"evidence_id": "index-evidence"}],
            },
        }]

        complete = [{
            "kind": "article",
            "article": {
                **title_only[0]["article"],
                "body": "Remove the line and bleed the system.",
                "steps": ["Remove the line", "Bleed the system"],
            },
        }]

        self.assertTrue(
            _catalog_needs_procedure_content_hydration(
                "brake line replacement procedure", title_only
            )
        )
        self.assertFalse(
            _catalog_needs_procedure_content_hydration(
                "brake line replacement procedure", complete
            )
        )
    def test_job_plan_falls_back_when_catalog_has_rows_but_not_requested_article_content(self):
        from autodata_ingestion.worker import run_job_plan

        vehicle = {"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US"}
        cached_catalog = [{
            "kind": "article",
            "article": {"article_id": "brake-1", "title": "Brake replacement"},
        }]
        hydrated_catalog = [{
            "kind": "article",
            "article": {
                "article_id": "oil-1",
                "title": "Oil pump replacement",
                "operations": [{"operation_id": "oil", "action": "Replace oil pump", "duration_hours": 2.0}],
                "evidence": [{"evidence_id": "oil-evidence"}],
            },
        }]
        with patch(
            "autodata_ingestion.knowledge_catalog.load_vehicle_knowledge_catalog",
            return_value=cached_catalog,
        ), patch(
            "autodata_ingestion.worker._load_autoapi_job_catalog",
            return_value=(hydrated_catalog, {"mode": "autoapi_fallback", "targeted_article_fetch_count": 1}),
        ) as fallback:
            with patch.dict(
                "os.environ",
                {"AUTODATA_OPENAI_JOB_PLANS_ENABLED": "0", "AUTODATA_SOURCE_PERSIST": "0"},
                clear=False,
            ):
                result = run_job_plan(json.dumps({"vehicle": vehicle, "query": "oil pump replacement"}))

        fallback.assert_called_once()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selected_articles"], ["oil-1"])

    def test_terra_translates_job_queries_and_composes_only_when_enabled(self):
        from autodata_ingestion.worker import run_job_plan

        request = json.dumps({
            "query": "charging fault",
            "vehicle": {"year": 2019, "make": "Chevrolet", "model": "Cruze", "region": "US"},
            "catalog": [{
                "article_id": "charging",
                "title": "Alternator service",
                "component": "alternator",
                "operations": [{
                    "operation_id": "remove", "action": "Remove the alternator",
                    "duration_hours": 1.0, "evidence_ids": ["e1"],
                }],
                "evidence": [{"evidence_id": "e1"}],
            }],
        })
        translation = {"components": ["alternator"], "source_queries": []}
        draft = {
            "title": "Alternator service", "warnings": [],
            "steps": [{
                "operation_id": "remove", "action": "Remove the alternator",
                "components": ["alternator"], "category": "required",
                "source_article_ids": ["charging"], "evidence_ids": ["e1"],
            }],
        }
        flags = {"AUTODATA_OPENAI_JOB_PLANS_ENABLED": "1", "OPENAI_API_KEY": "test-only"}
        with patch.dict(os.environ, flags, clear=True), patch.object(
            OpenAITerraClient, "complete_json", side_effect=[translation, draft],
        ) as generate:
            result = run_job_plan(request)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(result["source"]["query_translation"]["generation"], OPENAI_MODEL)
        self.assertEqual(result["procedure"]["generation"], OPENAI_MODEL)
        self.assertEqual(result["procedure"]["steps"][0]["source_article_ids"], ["charging"])

        flags["AUTODATA_OPENAI_PROCEDURE_COMPOSITION_ENABLED"] = "0"
        with patch.dict(os.environ, flags, clear=True), patch.object(
            OpenAITerraClient, "complete_json", return_value=translation,
        ) as generate:
            result = run_job_plan(request)
        generate.assert_called_once()
        self.assertEqual(result["selected_articles"], ["charging"])
        self.assertNotIn("llm_status", result)

    def test_terra_reuses_complete_model_revisions_without_relabeling_them(self):
        from autodata_ingestion.worker import _cached_derived_job_plan

        vehicle = {"year": 2019, "make": "Chevrolet", "model": "Cruze", "region": "US"}
        article = {
            "derived_components": ["alternator"], "contract_version": 5,
            "source_article_ids": ["charging"], "status": "ready",
            "procedure": {"steps": [{
                "components": ["alternator"], "instructions": ["Disconnect the alternator harness."],
            }]},
        }
        flags = {"AUTODATA_OPENAI_PROCEDURE_COMPOSITION_ENABLED": "1", "OPENAI_API_KEY": "test-only"}
        with patch.dict(os.environ, flags, clear=True):
            for model in [OPENAI_MODEL, "mercury-2", "mercury-3", "generated"]:
                article["model"] = article["procedure"]["generation"] = model
                cached = _cached_derived_job_plan("alternator", vehicle, [article])
                self.assertEqual(cached["procedure"]["generation"], model)
            article["model"] = article["procedure"]["generation"] = "deterministic"
            self.assertIsNone(_cached_derived_job_plan("alternator", vehicle, [article]))
            del os.environ["OPENAI_API_KEY"]
            cached = _cached_derived_job_plan("alternator", vehicle, [article])
            self.assertEqual(cached["procedure"]["generation"], "deterministic")

    def test_bankone_job_catalog_uses_source_connector_v1_and_preserves_page_order(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from autodata_ingestion.worker import _load_autoapi_job_catalog

        class Client:
            base_url = "https://bankone.test"
            def resolve_vehicle(self, selector):
                self.selector = selector
                return SimpleNamespace(body={"candidates": [{"opaque_ref": "opaque/vehicle"}]})
            def list_articles(self, vehicle_ref, cursor=None):
                self.calls = getattr(self, "calls", []) + [(vehicle_ref, cursor)]
                rows = [{"opaque_ref": "article-1", "title": "Z first", "category": "Repair"}] if cursor is None else [{"opaque_ref": "article-2", "title": "A second", "category": "Repair"}]
                return SimpleNamespace(body={"articles": rows}, complete=cursor is not None, next_cursor="page-2" if cursor is None else None, persisted_provider="autoapi", source_revision="r1", source_locator="https://bankone.test/list", request_id=f"req-{len(self.calls)}")
        client = Client()
        from autodata_ingestion.source_bundle import SourceBundle
        normalized_vehicle = {"vehicle_key": "toyota-rav4-1999-us"}
        normalized_articles = tuple({"article_id": value, "title": title, "content_status": "list_only"} for value, title in (("autoapi:opaque/vehicle:article-1", "Z first"), ("autoapi:opaque/vehicle:article-2", "A second")))
        bundle = SourceBundle("ready", normalized_vehicle, (), (), (), (), normalized_articles, (), (), (), (), ())
        with patch("autodata_ingestion.source_connector_client.source_connector_registry", return_value={"bankone": client}), patch("autodata_ingestion.source_bundle.normalize_source_bundle", return_value=bundle) as normalize:
            records, info = _load_autoapi_job_catalog({"year": 1999, "make": "Toyota", "model": "RAV4", "region": "US"}, object())

        self.assertEqual(client.calls, [("opaque/vehicle", None), ("opaque/vehicle", "page-2")])
        self.assertEqual([row["article"]["title"] for row in records], ["Z first", "A second"])
        self.assertEqual(info["source_provider"], "bankone")
        self.assertEqual(normalize.call_args.kwargs["preserve_article_order"], True)

    def test_job_plan_ignores_persisted_composition_and_never_persists_new_composition(self):
        from autodata_ingestion.worker import run_job_plan

        vehicle = {"year": 1997, "make": "Toyota", "model": "RAV4", "region": "US"}
        derived = {
            "vehicle_key": "toyota-rav4-1997-us",
            "kind": "article",
            "article": {
                "article_id": "combined:1997-toyota-rav4:water_pump:v1",
                "title": "water pump service",
                "status": "ready",
                "contract_version": 5,
                "derived_components": ["water_pump"],
                "source_article_ids": ["P:1"],
                "evidence_ids": ["evidence-1"],
                "derived_revision_id": "revision-1",
                "source_version": "source-v1",
                "labor": {"total_labor_hours": 3.9},
                "procedure": {
                    "title": "water pump service",
                    "steps": [
                        {
                            "action": "Replace water pump",
                            "components": ["water_pump"],
                            "instructions": [
                                "Remove the timing cover and replace the water pump gasket."
                            ],
                        }
                    ],
                },
            },
            "evidence": [],
        }
        source_catalog = [{
            "kind": "article",
            "article": {
                "article_id": "water-pump-source-1",
                "title": "Water pump replacement",
                "component": "water_pump",
                "body": "Remove the water pump and install a replacement using the source procedure.",
                "operations": [{"operation_id": "water-pump", "action": "Replace water pump"}],
                "procedure": {"steps": [{
                    "action": "Replace water pump",
                    "components": ["water_pump"],
                    "instructions": ["Remove the water pump and install a replacement using the source procedure."],
                }]},
            },
        }]
        with patch("autodata_ingestion.knowledge_catalog.load_vehicle_knowledge_catalog", return_value=[derived]), patch(
            "autodata_ingestion.worker._load_autoapi_job_catalog",
            return_value=(source_catalog, {"mode": "autoapi_fallback", "targeted_article_fetch_count": 1}),
        ) as source_fetch, patch(
            "autodata_ingestion.derived_article_persistence.persist_derived_article",
            side_effect=AssertionError("the composed response must never be persisted"),
        ) as persist_composition:
            with patch.dict("os.environ", {"AUTODATA_DERIVED_ARTICLE_CACHE_ENABLED": "1", "AUTODATA_SOURCE_PERSIST": "1"}, clear=False):
                result = run_job_plan(json.dumps({"vehicle": vehicle, "query": "water pump replacement"}))

        source_fetch.assert_called_once()
        persist_composition.assert_not_called()
        self.assertEqual(result["selected_articles"], ["water-pump-source-1"])
        self.assertNotIn("derived_article_persistence", result)
        self.assertFalse(result.get("cache_hit", False))

    def test_unknown_structured_source_can_use_opt_in_terra_extractor(self):
        from autodata_ingestion.source_adapters import NormalizationCandidate
        from autodata_ingestion.worker import _collect_connector

        resource = SourceResource.from_bytes(
            "provider://vehicle/unknown.json",
            "source-v1",
            b'{"providerPayload":{"headline":"Brake connector bulletin"}}',
            "application/json",
        )

        class FakeConnector:
            def fetch(self, request):
                self.request = request
                return [resource]

        candidate = NormalizationCandidate(
            "article",
            "mercury2:article:stable",
            {
                "id": "TSB-42",
                "title": "Brake connector bulletin",
                "body": "Inspect the brake connector.",
            },
            "providerPayload.article",
        )
        identity = NormalizationCandidate(
            "vehicle_identity",
            "mercury2:vehicle_identity:stable",
            {"year": 2019, "make": "Cadillac", "model": "Escalade ESV"},
            "providerPayload.vehicle",
        )
        with patch.dict(
            "os.environ",
            {"AUTODATA_OPENAI_EXTRACTION_ENABLED": "1"},
            clear=False,
        ):
            with patch(
                "autodata_ingestion.openai_terra.OpenAITerraClient.from_environment",
                return_value=object(),
            ) as client_factory:
                with patch(
                    "autodata_ingestion.model_tasks.TerraSourceExtractor.extract",
                    return_value=(identity, candidate),
                ) as extract:
                    artifacts, bundle, quality = _collect_connector(FakeConnector())

        self.assertEqual(artifacts[0].metadata["extraction_mode"], OPENAI_MODEL)
        self.assertEqual(artifacts[0].metadata["candidate_count"], 2)
        self.assertEqual(bundle.articles[0]["article_id"], "TSB-42")
        self.assertEqual(quality.status, "needs_review")
        client_factory.assert_called_once_with()
        extract.assert_called_once()

    def test_idle_run_reports_fast_lane_identity(self):
        result = run_once()

        self.assertEqual(result, {"worker": "ingestion", "lane": "fast", "status": "idle"})

    def test_configured_vehicle_list_returns_deterministic_structured_selection(self):
        with patch.dict(
            "os.environ",
            {
                "AUTODATA_SOURCE_DIRECTORY": "",
                "AUTODATA_SOURCE_URI": "",
                "AUTODATA_FAST_EVENT_JSON": "",
                "AUTODATA_VEHICLE_LIST_JSON": json.dumps([
                    {"model_year": "99", "make": "Chevy", "model": "Silverado 1500", "region": "US", "drivetrain": "2wd"},
                    {"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US", "drivetrain": "2WD", "engine_displacement_l": 5.3},
                ]),
            },
            clear=False,
        ):
            result = run_once()

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["vehicle_count"], 1)
        self.assertEqual(result["vehicles"][0]["vehicle_id_key"], "chevrolet-silverado-1500-1999-us")
        self.assertEqual(len(result["vehicles"][0]["configurations"]), 2)

    def test_configured_vehicle_list_surfaces_conflicting_dimensions_as_review(self):
        from autodata_ingestion.worker import run_vehicle_selection

        result = run_vehicle_selection(
            json.dumps(
                [
                    {
                        "year": 1999,
                        "make": "Chevrolet",
                        "model": "Silverado 1500",
                        "region": "US",
                        "drivetrain": "2WD",
                    },
                    {
                        "year": 1999,
                        "make": "Chevrolet",
                        "model": "Silverado 1500",
                        "region": "US",
                        "drivetrain": "4WD",
                    },
                ]
            )
        )

        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(
            result["vehicles"][0]["configurations"][-1]["status"],
            "needs_review",
        )

    def test_configured_vehicle_list_can_persist_identity_observations(self):
        from autodata_ingestion import vehicle_selection_persistence

        values = [
            {"year": 1999, "make": "Chevy", "model": "Silverado 1500", "region": "US", "drivetrain": "2wd"},
            {"year": 1999, "make": "Chevrolet", "model": "Silverado 1500", "region": "US", "drivetrain": "2WD", "engine_displacement_l": 5.3},
        ]
        with patch(
            "autodata_ingestion.vehicle_selection_persistence.persist_vehicle_selection_list",
            return_value={
                "status": "persisted",
                "observation_count": 2,
                "observations": [
                    {
                        "vehicle_id": "vehicle-1",
                        "vehicle_key": "chevrolet-silverado-1500-1999-us",
                        "vehicle_configuration_id": "configuration-1",
                        "configuration_key": "chevrolet-silverado-1500-1999-us",
                        "observation_id": "observation-1",
                        "resolution_status": "matched",
                    },
                    {
                        "vehicle_id": "vehicle-1",
                        "vehicle_key": "chevrolet-silverado-1500-1999-us",
                        "vehicle_configuration_id": "configuration-2",
                        "configuration_key": "chevrolet-silverado-1500-1999-us-engine-5-3l",
                        "observation_id": "observation-2",
                        "resolution_status": "matched",
                    },
                ],
            },
        ) as persist:
            with patch.dict(
                "os.environ",
                {
                    "AUTODATA_SOURCE_DIRECTORY": "",
                    "AUTODATA_SOURCE_URI": "",
                    "AUTODATA_FAST_EVENT_JSON": "",
                    "AUTODATA_VEHICLE_LIST_JSON": json.dumps(values),
                    "AUTODATA_SOURCE_PERSIST": "1",
                    "AUTODATA_SOURCE_REGION": "US",
                },
                clear=False,
            ):
                result = run_once()

        self.assertEqual(result["persistence"]["status"], "persisted")
        self.assertEqual(result["vehicles"][0]["vehicle_id"], "vehicle-1")
        self.assertEqual(
            result["vehicles"][0]["configurations"][1]["vehicle_configuration_id"],
            "configuration-2",
        )
        persist.assert_called_once()
        self.assertEqual(persist.call_args.args[0], values)

    def test_cached_derived_article_rejects_label_only_procedure(self):
        from autodata_ingestion.worker import _cached_derived_job_plan

        vehicle = {"year": 1997, "make": "Toyota", "model": "RAV4", "region": "US"}
        article = {
            "derived_components": ["oil_pump", "water_pump"],
            "source_article_ids": ["oil-1", "water-1"],
            "labor": {
                "operations": [
                    {"operation_id": "oil", "action": "Replace oil pump", "components": ["oil_pump"]},
                    {"operation_id": "water", "action": "Replace water pump", "components": ["water_pump"]},
                ]
            },
            "procedure": {
                "steps": [
                    {"action": "Replace oil pump", "components": ["oil_pump"]},
                    {"action": "Replace water pump", "components": ["water_pump"]},
                ]
            },
        }

        self.assertIsNone(
            _cached_derived_job_plan(
                "oil pump and water pump replacement",
                vehicle,
                [{"article": article}],
            )
        )

    def test_cached_derived_article_accepts_source_instruction_text(self):
        from autodata_ingestion.worker import _cached_derived_job_plan

        vehicle = {"year": 1997, "make": "Toyota", "model": "RAV4", "region": "US"}
        article = {
            "article_id": "combined:rav4:oil-water:v1",
            "derived_components": ["oil_pump", "water_pump"],
            "source_article_ids": ["oil-1", "water-1"],
            "status": "ready",
            "contract_version": 5,
            "model": "mercury-2",
            "labor": {"operations": [
                {"operation_id": "oil", "action": "Replace oil pump", "components": ["oil_pump"]},
                {"operation_id": "water", "action": "Replace water pump", "components": ["water_pump"]},
            ]},
            "procedure": {"steps": [
                {"action": "Replace oil pump", "components": ["oil_pump"], "instructions": ["Remove the oil pan and clean the strainer before releasing the pump body."]},
                {"action": "Replace water pump", "components": ["water_pump"], "instructions": ["Drain coolant, remove the bypass connection, and replace the pump seals."]},
            ]},
        }

        result = _cached_derived_job_plan(
            "oil pump and water pump replacement",
            vehicle,
            [{"article": article}],
        )
        self.assertIsNotNone(result)
        self.assertTrue(result["cache_hit"])

    def test_cached_derived_article_accepts_persisted_markdown_body(self):
        from autodata_ingestion.worker import _cached_derived_job_plan

        vehicle = {"year": 1997, "make": "Toyota", "model": "RAV4", "region": "US"}
        article = {
            "article_id": "combined:rav4:oil-water:v2",
            "title": "Oil and water pump service",
            "body": "# Oil and water pump service\n\nDisconnect the battery. Remove the timing cover. Replace the pumps. Reassemble and verify leaks.",
            "derived_components": ["oil_pump", "water_pump"],
            "source_article_ids": ["oil-1", "water-1"],
            "status": "needs_review",
            "contract_version": 5,
            "model": "mercury-2",
            "labor": {"operations": [
                {"operation_id": "oil", "action": "Replace oil pump", "components": ["oil_pump"]},
                {"operation_id": "water", "action": "Replace water pump", "components": ["water_pump"]},
            ]},
            "procedure": {"steps": [
                {"action": "Replace oil pump", "components": ["oil_pump"]},
                {"action": "Replace water pump", "components": ["water_pump"]},
            ]},
        }

        result = _cached_derived_job_plan(
            "oil pump and water pump replacement",
            vehicle,
            [{"article": article}],
        )

        self.assertIsNotNone(result)
        self.assertTrue(result["cache_hit"])

    def test_cached_derived_article_infers_components_from_persisted_steps(self):
        from autodata_ingestion.worker import _cached_derived_job_plan

        vehicle = {"year": 1997, "make": "Toyota", "model": "RAV4", "region": "US"}
        article = {
            "article_id": "combined:rav4:oil-water:v2",
            "title": "Oil and water pump service",
            "body": "# Oil and water pump service\n\nRemove shared covers, replace both pumps, and verify leaks.",
            "derived_components": [],
            "source_article_ids": ["oil-1", "water-1"],
            "status": "needs_review",
            "contract_version": 5,
            "model": "mercury-2",
            "procedure": {"steps": [
                {"action": "Replace oil pump", "components": ["oil_pump"]},
                {"action": "Replace water pump", "components": ["water_pump"]},
            ]},
        }

        result = _cached_derived_job_plan(
            "oil pump and water pump replacement",
            vehicle,
            [{"article": article}],
        )

        self.assertIsNotNone(result)
        self.assertTrue(result["cache_hit"])

    def test_derived_r_and_r_labels_require_source_hydration(self):
        from autodata_ingestion.worker import _catalog_needs_procedure_content_hydration

        catalog = [{
            "kind": "article",
            "article": {
                "derived_components": ["oil_pump", "water_pump"],
                "procedure": {"steps": [
                    {"action": "Engine Oil Pump R&R", "components": ["oil_pump"]},
                    {"action": "Water Pump R&R", "components": ["water_pump"]},
                ]},
            },
        }]

        self.assertTrue(
            _catalog_needs_procedure_content_hydration(
                "oil pump and water pump replacement procedure", catalog
            )
        )

    def test_oil_water_catalog_requires_timing_belt_individual(self):
        from autodata_ingestion.worker import _catalog_needs_procedure_content_hydration

        body = "1. Remove the cover.\n2. Remove the pump.\n" * 5
        catalog = [
            {
                "kind": "article",
                "article": {
                    "article_id": "oil-1",
                    "component": "oil_pump",
                    "title": "Oil Pump Removal",
                    "body": body,
                    "steps": ["Remove oil pump"],
                },
            },
            {
                "kind": "article",
                "article": {
                    "article_id": "water-1",
                    "component": "water_pump",
                    "title": "Water Pump Removal",
                    "body": body,
                    "steps": ["Remove water pump"],
                },
            },
        ]
        self.assertTrue(
            _catalog_needs_procedure_content_hydration(
                "oil pump and water pump replacement procedure", catalog
            )
        )
        catalog.append(
            {
                "kind": "article",
                "article": {
                    "article_id": "timing-1",
                    "component": "timing_belt",
                    "title": "Timing Belt Removal",
                    "body": body,
                    "steps": ["Remove timing belt"],
                },
            }
        )
        self.assertFalse(
            _catalog_needs_procedure_content_hydration(
                "oil pump and water pump replacement procedure", catalog
            )
        )

    def test_configured_article_url_returns_normalized_article_and_evidence_json(self):
        from autodata_ingestion.worker import run_article_url

        resource = SourceResource.from_bytes(
            "https://source.example/tsb-42",
            "v1",
            b'<html><head><meta name="vehicle" content="2019 Cadillac Escalade ESV"><meta name="article:id" content="TSB-42"><meta property="og:title" content="Brake connector bulletin"></head><body><article><p>Inspect connector.</p></article></body></html>',
            "text/html",
        )
        with patch("autodata_ingestion.http_connector.HttpSourceConnector") as connector_class:
            connector_class.return_value.fetch.return_value = [resource]
            with patch.dict("os.environ", {"AUTODATA_SOURCE_VERSION": "v1", "AUTODATA_SOURCE_REQUEST_HEADERS_JSON": "", "AUTODATA_SOURCE_PERSIST": "0"}, clear=False):
                result = run_article_url(
                    resource.source_uri,
                    json.dumps({"year": 2019, "make": "Cadillac", "model": "Escalade ESV", "region": "US"}),
                )

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["vehicle"]["vehicle_key"], "cadillac-escalade-esv-2019-us")
        self.assertEqual(result["articles"][0]["article_id"], "TSB-42")
        self.assertTrue(result["evidence"])

    def test_configured_article_url_persists_ready_intake_when_enabled(self):
        from autodata_ingestion.worker import run_article_url

        resource = SourceResource.from_bytes(
            "https://source.example/tsb-42",
            "v1",
            b'<html><head><meta name="vehicle" content="2019 Cadillac Escalade ESV"><meta name="article:id" content="TSB-42"><meta property="og:title" content="Brake connector bulletin"></head><body><article><p>Inspect connector.</p></article></body></html>',
            "text/html",
        )
        with patch("autodata_ingestion.http_connector.HttpSourceConnector") as connector_class:
            connector_class.return_value.name = "http"
            connector_class.return_value.fetch.return_value = [resource]
            with patch(
                "autodata_ingestion.bundle_persistence.persist_source_bundle",
                return_value={"status": "ready", "vehicle_id": "vehicle-1"},
            ) as persist:
                with patch.dict(
                    "os.environ",
                    {"AUTODATA_SOURCE_PERSIST": "1", "AUTODATA_SOURCE_REQUEST_HEADERS_JSON": ""},
                    clear=False,
                ):
                    result = run_article_url(
                        resource.source_uri,
                        json.dumps({"year": 2019, "make": "Cadillac", "model": "Escalade ESV", "region": "US"}),
                    )

        self.assertEqual(result["persistence"]["vehicle_id"], "vehicle-1")
        persist.assert_called_once()
        self.assertEqual(persist.call_args.kwargs["adapter_name"], "http")

    def test_configured_knowledge_request_returns_catalog_hit_without_http_fetch(self):
        from autodata_ingestion.worker import run_vehicle_knowledge

        request = {
            "vehicle": {"year": 1999, "make": "Chevy", "model": "Silverado 1500", "region": "US"},
            "query": "brake connector",
            "catalog": [
                {
                    "vehicle_key": "chevrolet-silverado-1500-1999-us",
                    "kind": "article",
                    "article": {"article_id": "TSB-42", "title": "Brake connector bulletin"},
                    "evidence": [],
                }
            ],
        }

        with patch.dict(
            "os.environ",
            {
                "AUTODATA_SOURCE_DIRECTORY": "",
                "AUTODATA_SOURCE_URI": "",
                "AUTODATA_FAST_EVENT_JSON": "",
                "AUTODATA_ARTICLE_URI": "",
                "AUTODATA_KNOWLEDGE_REQUEST_JSON": json.dumps(request),
            },
            clear=False,
        ):
            result = run_once()

        self.assertEqual(result["status"], "cache_hit")
        self.assertEqual(result["vehicle"]["make"], "Chevrolet")
        self.assertEqual(result["results"][0]["article"]["article_id"], "TSB-42")

    def test_configured_knowledge_request_fetches_on_catalog_miss(self):
        from autodata_ingestion.worker import run_vehicle_knowledge

        source_uri = "https://source.example/{vehicle_key}/{drivetrain}/{engine_displacement_l}?q={query}"
        resource = SourceResource.from_bytes(
            "https://source.example/chevrolet-silverado-1500-1999-us/2WD/5.3?q=brake%20connector",
            "source-v1",
            b'<html><head><meta name="vehicle" content="1999 Chevrolet Silverado 1500"><meta name="article:id" content="TSB-42"><meta property="og:title" content="Brake connector bulletin"></head><body><article><p>Inspect the brake connector.</p></article></body></html>',
            "text/html",
        )
        with patch("autodata_ingestion.http_connector.HttpSourceConnector") as connector_class:
            connector_class.return_value.fetch.return_value = [resource]
            with patch(
                "autodata_ingestion.bundle_persistence.persist_source_bundle",
                return_value={"status": "ready", "vehicle_id": "vehicle-1"},
            ) as persist:
                with patch.dict(
                    "os.environ",
                    {"AUTODATA_SOURCE_PERSIST": "1", "AUTODATA_SOURCE_REQUEST_HEADERS_JSON": ""},
                    clear=False,
                ):
                    result = run_vehicle_knowledge(
                        json.dumps(
                            {
                                "vehicle": {
                                    "year": 1999,
                                    "make": "Chevy",
                                    "model": "Silverado 1500",
                                    "region": "US",
                                    "drivetrain": "2wd",
                                    "engine_displacement_l": 5.3,
                                },
                                "query": "brake connector",
                                "source_uri_template": source_uri,
                            }
                        )
                    )

        self.assertEqual(result["status"], "fetched")
        self.assertEqual(result["results"][0]["article"]["article_id"], "TSB-42")
        connector_class.assert_called_once()
        self.assertEqual(
            connector_class.call_args.args[0],
            "https://source.example/chevrolet-silverado-1500-1999-us/2WD/5.3?q=brake%20connector",
        )
        persist.assert_called_once()
        self.assertEqual(persist.call_args.kwargs["adapter_name"], "knowledge-fallback")

    def test_configured_knowledge_request_reads_database_catalog_when_not_supplied(self):
        from autodata_ingestion.worker import run_vehicle_knowledge

        with patch(
            "autodata_ingestion.knowledge_catalog.load_vehicle_knowledge_catalog",
            return_value=[
                {
                    "vehicle_key": "chevrolet-silverado-1500-1999-us",
                    "kind": "article",
                    "article": {
                        "article_id": "TSB-42",
                        "title": "Brake connector bulletin",
                    },
                    "evidence": [],
                }
            ],
        ) as load_catalog:
            result = run_vehicle_knowledge(
                json.dumps(
                    {
                        "vehicle": {
                            "year": 1999,
                            "make": "Chevy",
                            "model": "Silverado 1500",
                            "region": "US",
                        },
                        "query": "brake connector",
                    }
                )
            )

        self.assertEqual(result["status"], "cache_hit")
        self.assertEqual(result["results"][0]["article"]["article_id"], "TSB-42")
        load_catalog.assert_called_once()

    def test_configured_source_directory_runs_the_normalization_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "name.json").write_bytes(b'{"body":"2019 Cadillac Escalade ESV - 2WD"}')
            (root / "procedure").write_bytes(b"<html><body>Connector procedure</body></html>")

            with patch.dict(
                "os.environ",
                {
                    "AUTODATA_SOURCE_DIRECTORY": directory,
                    "AUTODATA_SOURCE_VERSION": "drop-v1",
                    "AUTODATA_SOURCE_REGION": "US",
                    "AUTODATA_SOURCE_PERSIST": "0",
                },
                clear=False,
            ):
                result = run_once()

        self.assertEqual(result["worker"], "ingestion")
        self.assertEqual(result["lane"], "fast")
        self.assertEqual(result["bundle_status"], "ready")
        self.assertEqual(result["quality_status"], "needs_review")
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["vehicle_key"], "cadillac-escalade-esv-2019-us")
        self.assertEqual(result["source_artifacts"], 2)
        self.assertEqual(result["quarantined"], 0)

    def test_configured_http_source_runs_through_the_same_pipeline(self):
        resource = SourceResource.from_bytes(
            "https://source.example/vehicle",
            "http-drop-v1",
            b'{"body":"2019 Cadillac Escalade ESV"}',
            "application/json",
        )
        with patch("autodata_ingestion.http_connector.HttpSourceConnector") as connector_class:
            connector_class.return_value.fetch.return_value = [resource]
            with patch.dict(
                "os.environ",
                {
                    "AUTODATA_SOURCE_DIRECTORY": "",
                    "AUTODATA_SOURCE_URI": "https://source.example/vehicle",
                    "AUTODATA_SOURCE_VERSION": "http-drop-v1",
                    "AUTODATA_SOURCE_REGION": "US",
                    "AUTODATA_SOURCE_REQUEST_HEADERS_JSON": '{"X-Source-Token":"local-test"}',
                    "AUTODATA_SOURCE_PERSIST": "0",
                },
                clear=False,
            ):
                result = run_once()

        connector_class.assert_called_once()
        self.assertEqual(connector_class.call_args.args[:2], ("https://source.example/vehicle", "http-drop-v1"))
        self.assertEqual(connector_class.call_args.kwargs["request_headers"], {"X-Source-Token": "local-test"})
        self.assertEqual(result["bundle_status"], "ready")
        self.assertEqual(result["quality_status"], "needs_review")
        self.assertEqual(result["vehicle_key"], "cadillac-escalade-esv-2019-us")
        self.assertEqual(result["source_artifacts"], 1)

    def test_module_entrypoint_does_not_preload_itself(self):
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
        environment["AUTODATA_WORKER_ONCE"] = "1"
        for variable in ("AUTODATA_SOURCE_DIRECTORY", "AUTODATA_SOURCE_URI"):
            environment.pop(variable, None)

        completed = subprocess.run(
            [sys.executable, "-m", "autodata_ingestion.worker"],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )

        self.assertNotIn("RuntimeWarning", completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {"worker": "ingestion", "lane": "fast", "status": "idle"})

    def test_fast_event_json_dispatches_a_source_descriptor_through_the_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "vehicle.json").write_bytes(b'{"body":"2019 Cadillac Escalade ESV"}')
            fast_event = {
                "event_id": "event-1",
                "event_type": "dataset.fast.requested",
                "event_version": 1,
                "occurred_at": "2026-09-03T12:00:00+00:00",
                "producer": "payment-reconciler",
                "request_id": "request-1",
                "projection_id": "projection-1",
                "revision_id": None,
                "correlation_id": "correlation-1",
                "idempotency_key": "fast-request-1",
                "payload": {
                    "vehicle_key": "cadillac-escalade-esv-2019-us",
                    "region": "US",
                    "source": {"kind": "directory", "location": directory, "version": "drop-v1"},
                },
            }
            with patch.dict(
                "os.environ",
                {
                    "AUTODATA_SOURCE_DIRECTORY": "",
                    "AUTODATA_SOURCE_URI": "",
                    "AUTODATA_FAST_EVENT_JSON": json.dumps(fast_event),
                    "AUTODATA_SOURCE_PERSIST": "0",
                },
                clear=False,
            ):
                result = run_once()

        self.assertEqual(result["request_id"], "request-1")
        self.assertEqual(result["projection_id"], "projection-1")
        self.assertEqual(result["idempotency_key"], "fast-request-1")
        self.assertEqual(result["bundle_status"], "ready")
        self.assertEqual(result["vehicle_key"], "cadillac-escalade-esv-2019-us")

    def test_persistent_fast_event_passes_projection_identity_to_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "vehicle.json").write_bytes(b'{"body":"2019 Cadillac Escalade ESV"}')
            fast_event = {
                "event_id": "event-2",
                "event_type": "dataset.fast.requested",
                "event_version": 1,
                "occurred_at": "2026-09-03T12:00:00+00:00",
                "producer": "payment-reconciler",
                "request_id": "request-2",
                "projection_id": "projection-2",
                "correlation_id": "correlation-2",
                "idempotency_key": "fast-request-2",
                "payload": {
                    "vehicle_key": "cadillac-escalade-esv-2019-us",
                    "region": "US",
                    "source": {"kind": "directory", "location": directory, "version": "drop-v2"},
                },
            }
            with patch(
                "autodata_ingestion.bundle_persistence.persist_source_bundle",
                return_value={"status": "viewable", "publication": {"published": True}},
            ) as persist:
                with patch.dict(
                    "os.environ",
                    {
                        "AUTODATA_SOURCE_DIRECTORY": "",
                        "AUTODATA_SOURCE_URI": "",
                        "AUTODATA_FAST_EVENT_JSON": json.dumps(fast_event),
                        "AUTODATA_SOURCE_PERSIST": "1",
                    },
                    clear=False,
                ):
                    result = run_once()

        self.assertEqual(result["persistence_status"], "viewable")
        publication = persist.call_args.kwargs["publication"]
        self.assertEqual(publication.request_id, "request-2")
        self.assertEqual(publication.projection_id, "projection-2")
        self.assertEqual(publication.idempotency_key, "fast-request-2")

    def test_nats_once_delegates_to_the_durable_consumer(self):
        with patch("autodata_ingestion.consumer.consume_once", new_callable=AsyncMock) as consume:
            consume.return_value = {"status": "idle", "received": 0}

            from autodata_ingestion.worker import run_nats_once

            result = run_nats_once()

        self.assertEqual(result, {"status": "idle", "received": 0})
        consume.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
