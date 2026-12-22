import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from autodata_ingestion.vehicle_selection_persistence import (  # noqa: E402
    persist_vehicle_selection_list,
)


class RecordingCursor:
    def __init__(self):
        self.calls = []
        self.last_query = ""

    def execute(self, query, params):
        self.last_query = query
        self.calls.append((query, params))

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def fetchone(self):
        if "FROM source_snapshots" in self.last_query:
            return ("snapshot-1",)
        if "FROM vehicle_identity_bases" in self.last_query:
            return None
        return (self.calls[-1][1][0],)


class RecordingConnection:
    def __init__(self, cursor):
        self.cursor_value = cursor
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return self.cursor_value

    def commit(self):
        self.committed = True


class VehicleSelectionPersistenceTests(unittest.TestCase):
    def test_persists_coarse_and_rich_rows_under_one_vehicle_family(self):
        values = [
            {
                "year": "99",
                "make": "Chevy",
                "model": "Silverado 1500",
                "region": "US",
                "drivetrain": "2wd",
            },
            {
                "year": 1999,
                "make": "Chevrolet",
                "model": "Silverado 1500",
                "region": "US",
                "drivetrain": "2WD",
                "engine_displacement_l": 5.3,
            },
        ]
        cursor = RecordingCursor()
        connection = RecordingConnection(cursor)

        with patch(
            "autodata_ingestion.vehicle_selection_persistence.store_source_artifacts"
        ) as store_artifacts:
            fake_json = types.ModuleType("psycopg.types.json")
            fake_json.Jsonb = lambda value: value
            fake_types = types.ModuleType("psycopg.types")
            fake_types.json = fake_json
            fake_psycopg = types.ModuleType("psycopg")
            fake_psycopg.connect = lambda **_kwargs: connection
            with patch.dict(
                sys.modules,
                {
                    "psycopg": fake_psycopg,
                    "psycopg.types": fake_types,
                    "psycopg.types.json": fake_json,
                },
            ):
                with patch.dict("os.environ", {"AUTODATA_POSTGRES_PASSWORD": "test-only"}):
                    result = persist_vehicle_selection_list(
                        values,
                        source_uri="file://selectors/vehicles.json",
                        source_version="selectors-v1",
                    )

        self.assertEqual(result["status"], "persisted")
        self.assertEqual(result["source_snapshot_id"], "snapshot-1")
        self.assertEqual(result["observation_count"], 2)
        self.assertEqual(
            [item["vehicle_key"] for item in result["observations"]],
            ["chevrolet-silverado-1500-1999-us"] * 2,
        )
        self.assertEqual(
            result["observations"][0]["configuration_key"],
            "chevrolet-silverado-1500-1999-us",
        )
        self.assertEqual(
            result["observations"][1]["configuration_key"],
            "chevrolet-silverado-1500-1999-us-engine-5-3l",
        )
        self.assertTrue(connection.committed)
        store_artifacts.assert_called_once()
        self.assertEqual(len(store_artifacts.call_args.args[0]), 1)
        self.assertEqual(
            sum("vehicle_identity_observations" in query for query, _ in cursor.calls),
            2,
        )
        self.assertEqual(
            sum("INSERT INTO extraction_evidence" in query for query, _ in cursor.calls),
            2,
        )

    def _refresh_engines(self, rows, matches, *, trusted=True):
        cursor = RecordingCursor()
        cursor.fetchall = lambda: matches
        connection = RecordingConnection(cursor)
        modules = {
            "psycopg": types.SimpleNamespace(connect=lambda **kwargs: connection),
            "psycopg.types.json": types.SimpleNamespace(Jsonb=lambda value: value),
        }
        with patch.dict(sys.modules, modules), patch(
            "autodata_ingestion.vehicle_selection_persistence.store_source_artifacts"
        ):
            result = persist_vehicle_selection_list(
                rows, address="fixture:5432", trusted_source_markets=trusted
            )
        return [row["configuration_key"] for row in result["observations"]], cursor.calls

    def test_trusted_refresh_replays_a_verified_engine_split_with_unmodified_raw_rows(self):
        plain = "mazda-3-2013-us-engine-2-0l"
        labels = ["L4-2.0L (MZR)", "L4-2.0L (SKYACTIV-G)"]
        rows = [
            {
                "year": 2013, "make": "Mazda", "model": "3", "region": "US",
                "engine": label, "engine_label": label,
                "provider_mappings": [{"provider": "autoapitwo", "entity_type": "car",
                                       "provider_id": str(index), "provider_label": label}],
            }
            for index, label in enumerate(labels)
        ]
        matches = [(plain, "1", labels[1], "SKYACTIVG"), (plain, "0", labels[0], "MZR")]
        keys, calls = self._refresh_engines(rows, matches)
        self.assertEqual(keys, ["mazda-3-2013-us-trim-mzr-engine-2-0l", "mazda-3-2013-us-trim-skyactivg-engine-2-0l"])
        lookups = [params for query, params in calls if "JOIN vehicle_provider_mappings" in query]
        self.assertEqual(lookups, [([plain],)])
        saved = [params for query, params in calls if "INSERT INTO vehicle_identity_observations" in query]
        self.assertEqual([params[11] for params in saved], rows)
        self.assertEqual([params[12]["trim"] for params in saved], ["MZR", "SKYACTIVG"])
        self.assertTrue(all("trim" not in raw for raw in rows))

        keys, calls = self._refresh_engines(rows, matches, trusted=False)
        self.assertEqual(keys, [plain, plain])
        self.assertFalse(any("JOIN vehicle_provider_mappings" in query for query, _ in calls))

    def test_verified_split_fails_closed_on_unknown_or_ambiguous_source_identity(self):
        plain = "example-car-2024-us-engine-2-0l"
        label = "L4-2.0L (Type A)"
        row = {
            "year": 2024, "make": "Example", "model": "Car", "region": "US",
            "engine": label, "engine_label": label,
            "provider_mappings": [{"provider": "autoapitwo", "entity_type": "car",
                                   "provider_id": "source-a", "provider_label": label}],
        }
        for matches in [
            [(plain, "source-b", label, "A")],
            [(plain, "source-a", "L4-2.0L (Type B)", "B")],
            [(plain, "source-a", label, "A"), (plain, "source-a", label, "B")],
        ]:
            with self.subTest(matches=matches), self.assertRaisesRegex(ValueError, "exact source match"):
                self._refresh_engines([row], matches)

        matches = [(plain, "source-a", label, "A")]
        for changes in [
            {"provider_mappings": []}, {"provider_mappings": row["provider_mappings"] * 2},
            {"source_region": "CA"}, {"engine_label": "2.0L"},
        ]:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "exact source match"):
                self._refresh_engines([dict(row, **changes)], matches)
        keys, _ = self._refresh_engines([dict(row, region="CA"), dict(row, trim="Sport")], matches)
        self.assertEqual(keys, ["example-car-2024-ca-engine-2-0l", "example-car-2024-us-trim-sport-engine-2-0l"])

    def test_string_rows_use_the_import_default_region(self):
        cursor = RecordingCursor()
        connection = RecordingConnection(cursor)
        fake_json = types.ModuleType("psycopg.types.json")
        fake_json.Jsonb = lambda value: value
        fake_types = types.ModuleType("psycopg.types")
        fake_types.json = fake_json
        fake_psycopg = types.ModuleType("psycopg")
        fake_psycopg.connect = lambda **_kwargs: connection

        with patch("autodata_ingestion.vehicle_selection_persistence.store_source_artifacts"):
            with patch.dict(
                sys.modules,
                {
                    "psycopg": fake_psycopg,
                    "psycopg.types": fake_types,
                    "psycopg.types.json": fake_json,
                },
            ):
                with patch.dict("os.environ", {"AUTODATA_POSTGRES_PASSWORD": "test-only"}):
                    result = persist_vehicle_selection_list(
                        ["99 Chevy Silverado 1500 2wd"],
                        region="US",
                    )

        self.assertEqual(result["observations"][0]["vehicle_key"], "chevrolet-silverado-1500-1999-us")
        self.assertEqual(
            result["observations"][0]["configuration_key"],
            "chevrolet-silverado-1500-1999-us",
        )

    def test_persist_vehicle_selection_list_address_parameter(self):
        cursor = RecordingCursor()
        connection = RecordingConnection(cursor)
        captured_conninfo = {}

        def fake_connect(**kwargs):
            captured_conninfo.update(kwargs)
            return connection

        fake_json = types.ModuleType("psycopg.types.json")
        fake_json.Jsonb = lambda value: value
        fake_types = types.ModuleType("psycopg.types")
        fake_types.json = fake_json
        fake_psycopg = types.ModuleType("psycopg")
        fake_psycopg.connect = fake_connect

        with patch("autodata_ingestion.vehicle_selection_persistence.store_source_artifacts"):
            with patch.dict(
                sys.modules,
                {
                    "psycopg": fake_psycopg,
                    "psycopg.types": fake_types,
                    "psycopg.types.json": fake_json,
                },
            ):
                result = persist_vehicle_selection_list(
                    ["1999 Chevy Silverado 1500 2wd"],
                    region="US",
                    address="custom-db.internal:5499",
                )

        self.assertEqual(result["status"], "persisted")
        self.assertEqual(captured_conninfo.get("host"), "custom-db.internal")
        self.assertEqual(captured_conninfo.get("port"), 5499)


if __name__ == "__main__":
    unittest.main()
