import os
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "scripts/dev"))

from api_runtime_smoke import default_api_url  # noqa: E402
from smoke_local_stack import default_base_url  # noqa: E402


class APIRuntimeContractTests(unittest.TestCase):
    def read(self, relative_path: str) -> str:
        path = ROOT / relative_path
        self.assertTrue(path.is_file(), f"missing runtime file: {relative_path}")
        return path.read_text(encoding="utf-8")

    def test_compose_declares_postgres_api_runtime_smoke(self):
        compose = self.read("infra/compose/compose.yaml")
        self.assertIn('AUTODATA_PROJECTION_STORE: "postgres"', compose)
        self.assertIn("api-runtime-smoke:", compose)
        self.assertIn("scripts/dev/api_runtime_smoke.py", compose)
        self.assertIn("api:\n        condition: service_healthy", compose)

    def test_local_auth_mode_is_explicit_and_unavailable(self):
        for path in ('infra/compose/compose.yaml', 'docker-compose.base44.yml'):
            compose = self.read(path)
            self.assertIn('AUTODATA_ENV: "development"', compose)
            self.assertIn('AUTODATA_AUTH_MODE: "local"', compose)
            self.assertIn('AUTODATA_PUBLIC_ORIGIN: "https://localhost:', compose)
        ci = self.read('infra/compose/compose.ci.yaml')
        self.assertIn('AUTODATA_ENV: "test"', ci)
        self.assertIn('AUTODATA_AUTH_MODE: "local"', ci)

    def test_terra_is_only_available_to_local_ingestion_and_excluded_from_ci(self):
        import json
        import yaml

        local = yaml.safe_load(self.read("infra/compose/compose.yaml"))["services"]
        consumers = {"ingestion-worker", "ingestion-http"}
        self.assertEqual({name for name, service in local.items()
                          if "OPENAI_API_KEY" in service.get("environment", {})}, consumers)
        for name in consumers:
            self.assertEqual(local[name]["environment"]["OPENAI_API_KEY"], "${OPENAI_API_KEY-}")

        managed = yaml.safe_load(self.read("docker-compose.base44.yml"))["services"]
        secrets = json.loads(self.read(".base44/environment.json"))["secrets"]
        self.assertIn("OPENAI_API_KEY", {secret["name"] for secret in secrets})
        self.assertEqual({name for name, service in managed.items()
                          if "/run/base44/app.env" in service.get("env_file", [])}, {"ingestion-http"})
        # The managed key comes from the last env file. A blank environment
        # override here would silently disable job plans in Base44.
        self.assertNotIn("OPENAI_API_KEY", managed["ingestion-http"]["environment"])

        class ComposeLoader(yaml.SafeLoader):
            pass

        ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))
        ci = yaml.load(self.read("infra/compose/compose.ci.yaml"), Loader=ComposeLoader)["services"]
        for name in consumers:
            self.assertEqual(ci[name]["environment"]["OPENAI_API_KEY"], "")
            for feature in ("EXTRACTION", "JOB_PLANS", "PROCEDURE_COMPOSITION"):
                self.assertEqual(ci[name]["environment"][f"AUTODATA_OPENAI_{feature}_ENABLED"], "0")

    def test_catalog_image_storage_key_is_internal_only(self):
        store = self.read("apps/api-go/catalog_store.go")
        self.assertRegex(store, r'(?m)^[ \t]*StorageKey[ \t]+string[ \t]+`json:"-"`[ \t]*$')
        media_test = self.read("apps/api-go/catalog_media_test.go")
        self.assertIn("private/source-object/key", media_test)
        self.assertIn("storage_key", media_test)

    def test_api_docker_build_copies_all_embedded_web_assets(self):
        dockerfile = self.read("apps/api-go/Dockerfile")

        self.assertIn("COPY apps/api-go/dashboard ./apps/api-go/dashboard", dockerfile)
        self.assertIn("COPY apps/api-go/workshop ./apps/api-go/workshop", dockerfile)
        self.assertIn("COPY apps/api-go/workshop-admin ./apps/api-go/workshop-admin", dockerfile)

    def test_protected_workflow_runs_api_runtime_smoke_after_migrations(self):
        workflow = self.read(".github/workflows/autonomous-verification.yml")
        compose = "docker compose -f infra/compose/compose.yaml -f infra/compose/compose.ci.yaml"
        self.assertIn(
            f"{compose} up -d --wait api",
            workflow,
        )
        self.assertIn(f"{compose} run --rm api-runtime-smoke", workflow)
        self.assertLess(
            workflow.index(f"{compose} run migration-runner"),
            workflow.index(f"{compose} up -d --wait api"),
        )

    def test_runtime_smoke_checks_replay_ownership_and_invalid_input(self):
        script = self.read("scripts/dev/api_runtime_smoke.py")
        for expected in (
            "Idempotency-Key",
            "fast_lane_processing",
            "dataset_request_id",
            "HTTPError",
            "ENTITLEMENT_REQUIRED",
            "invalid-product",
            "sections",
        ):
            self.assertIn(expected, script)

    def test_fast_lane_fixture_persists_request_owner(self):
        fixture = self.read("workers/ingestion-python/src/autodata_ingestion/ingest_fixture.py")
        self.assertIn("processing_version, organization_id", fixture)
        self.assertIn("request_key,\n                    organization_id", fixture)

    def test_smoke_local_stack_resolves_base_url_from_environment(self):
        old_base = os.environ.get("AUTODATA_API_BASE_URL")
        old_addr = os.environ.get("AUTODATA_API_ADDR")
        try:
            os.environ["AUTODATA_API_BASE_URL"] = "http://127.0.0.1:18080"
            self.assertEqual(default_base_url(), "http://127.0.0.1:18080")

            del os.environ["AUTODATA_API_BASE_URL"]
            os.environ["AUTODATA_API_ADDR"] = ":18080"
            self.assertEqual(default_base_url(), "http://127.0.0.1:18080")

            del os.environ["AUTODATA_API_ADDR"]
            self.assertEqual(default_base_url(), "http://127.0.0.1:8080")
        finally:
            if old_base is not None:
                os.environ["AUTODATA_API_BASE_URL"] = old_base
            else:
                os.environ.pop("AUTODATA_API_BASE_URL", None)
            if old_addr is not None:
                os.environ["AUTODATA_API_ADDR"] = old_addr
            else:
                os.environ.pop("AUTODATA_API_ADDR", None)

    def test_api_runtime_smoke_resolves_base_url_consistently(self):
        old_url = os.environ.get("AUTODATA_API_URL")
        old_base = os.environ.get("AUTODATA_API_BASE_URL")
        old_addr = os.environ.get("AUTODATA_API_ADDR")
        try:
            os.environ["AUTODATA_API_URL"] = "http://127.0.0.1:9099"
            self.assertEqual(default_api_url(), "http://127.0.0.1:9099")

            del os.environ["AUTODATA_API_URL"]
            os.environ["AUTODATA_API_BASE_URL"] = "http://127.0.0.1:18080"
            self.assertEqual(default_api_url(), "http://127.0.0.1:18080")

            del os.environ["AUTODATA_API_BASE_URL"]
            os.environ["AUTODATA_API_ADDR"] = ":18080"
            self.assertEqual(default_api_url(), "http://127.0.0.1:18080")

            del os.environ["AUTODATA_API_ADDR"]
            self.assertEqual(default_api_url(), "http://127.0.0.1:8080")
        finally:
            if old_url is not None:
                os.environ["AUTODATA_API_URL"] = old_url
            else:
                os.environ.pop("AUTODATA_API_URL", None)
            if old_base is not None:
                os.environ["AUTODATA_API_BASE_URL"] = old_base
            else:
                os.environ.pop("AUTODATA_API_BASE_URL", None)
            if old_addr is not None:
                os.environ["AUTODATA_API_ADDR"] = old_addr
            else:
                os.environ.pop("AUTODATA_API_ADDR", None)


if __name__ == "__main__":
    unittest.main()


class CommerceRuntimeTests(unittest.TestCase):
    def test_commerce_mode_is_explicit_and_secrets_are_python_only(self):
        import yaml
        for relative in ('infra/compose/compose.yaml','docker-compose.base44.yml'):
            data=yaml.safe_load((ROOT/relative).read_text())
            for service in ('api','ingestion-http'):
                self.assertIn('AUTODATA_COMMERCE_MODE',data['services'][service]['environment'])
            self.assertNotIn('AUTODATA_STRIPE_SECRET_KEY',data['services']['api']['environment'])
            self.assertNotIn('AUTODATA_STRIPE_WEBHOOK_SECRET',data['services']['api']['environment'])
            self.assertIn('AUTODATA_STRIPE_SECRET_KEY',data['services']['ingestion-http']['environment'])
        project=__import__('tomllib').loads((ROOT/'workers/ingestion-python/pyproject.toml').read_text())
        self.assertIn('stripe==16.1.0',project['project']['dependencies'])
        dockerfile=(ROOT/'workers/ingestion-python/Dockerfile').read_text()
        self.assertIn("p['project']['dependencies']",dockerfile)
