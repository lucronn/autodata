from pathlib import Path
import sys
import uuid
import pytest
from lifecycle_support import fresh_database, seed_vehicle
from test_source_article_capture import capture_fixture
from autodata_ingestion.source_job_persistence import claim_source_job


def run_catalog(repo, fixture):
    from autodata_ingestion.catalog_coverage import (
        ensure_article_catalog_jobs,
        run_catalog_index_job,
    )

    vehicle = seed_vehicle(repo)
    ensure_article_catalog_jobs(repo, vehicle_id=vehicle, vehicle_configuration_id=None)
    for i in range(2):
        lease = claim_source_job(repo, worker_id=uuid.uuid4())
        run_catalog_index_job(
            repo, lease, registry=fixture.registry, object_store=fixture.objects
        )
    return vehicle


def page(ref, complete=True, cursor=None, title="Pump"):
    return {
        "complete": complete,
        "next_cursor": cursor,
        "articles": [{"opaque_ref": ref, "title": title, "resource_ref": "body"}],
    }


@pytest.mark.parametrize("completion", ["populated", "empty_page", "no_match"])
def test_catalog_retry_success_clears_error_and_schedule(
    fresh_database, capture_fixture, completion
):
    from autodata_ingestion.catalog_coverage import (
        ensure_article_catalog_jobs,
        run_catalog_index_job,
    )

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    ensure_article_catalog_jobs(repo, vehicle_id=vehicle, vehicle_configuration_id=None)
    with repo.connect() as conn:
        job = conn.execute(
            "SELECT * FROM source_fetch_jobs WHERE provider_slug='banktwo'"
        ).fetchone()
        conn.execute(
            "UPDATE source_fetch_jobs SET checkpoint=jsonb_build_object('retry_marker','preserve') WHERE source_fetch_job_id=%s",
            (job["source_fetch_job_id"],),
        )
    job_id = job["source_fetch_job_id"]
    capture_fixture.servers["banktwo"].error = 503
    lease = claim_source_job(repo, worker_id=uuid.uuid4(), job_id=job_id)
    run_catalog_index_job(
        repo, lease, registry=capture_fixture.registry, object_store=capture_fixture.objects
    )
    with repo.connect() as conn:
        failed = conn.execute(
            "SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job_id,)
        ).fetchone()
        assert failed["status"] == "failed"
        assert failed["error_code"] == "UPSTREAM_UNAVAILABLE"
        assert failed["retryable"] is True
        assert failed["next_attempt_at"] is not None
        assert failed["retry_count"] == 1
        assert failed["checkpoint"] == {"retry_marker": "preserve"}
    assert claim_source_job(repo, worker_id=uuid.uuid4(), job_id=job_id) is None
    # Move only the disposable fixture's scheduled time; use ordinary due admission.
    with repo.connect() as conn:
        conn.execute(
            "UPDATE source_fetch_jobs SET next_attempt_at=clock_timestamp()-interval '1 second' WHERE source_fetch_job_id=%s",
            (job_id,),
        )
    capture_fixture.servers["banktwo"].error = None
    if completion == "no_match":
        capture_fixture.servers["banktwo"].candidates = []
    else:
        capture_fixture.servers["banktwo"].pages = (
            [page("retry-success")]
            if completion == "populated"
            else [{"complete": True, "articles": []}]
        )
    lease = claim_source_job(repo, worker_id=uuid.uuid4(), job_id=job_id)
    assert lease.job_id == job_id
    assert lease.token == failed["lease_token"] + 1
    run_catalog_index_job(
        repo, lease, registry=capture_fixture.registry, object_store=capture_fixture.objects
    )
    with repo.connect() as conn:
        completed = conn.execute(
            "SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job_id,)
        ).fetchone()
        assert completed["status"] == completed["phase"] == "completed"
        assert completed["error_code"] is None
        assert completed["next_attempt_at"] is None
        assert completed["retryable"] is False
        assert completed["lease_owner"] is None
        assert completed["lease_expires_at"] is None
        assert completed["heartbeat_at"] is None
        assert completed["retry_count"] == 2
        assert completed["max_attempts"] == failed["max_attempts"] == 3
        assert completed["checkpoint"]["retry_marker"] == "preserve"
        assert completed["request_generation"] == job["request_generation"] == 0
        scope = conn.execute(
            "SELECT * FROM catalog_article_provider_scopes WHERE current_job_id=%s",
            (job_id,),
        ).fetchone()
        assert scope["status"] == "complete"
        assert scope["completed_generation"] == scope["generation"] == 0
        assert scope["row_count"] == (1 if completion == "populated" else 0)
        assert scope["error_code"] == (
            "NO_MATCHING_SOURCE_VEHICLE" if completion == "no_match" else None
        )
        assert conn.execute(
            "SELECT count(*) AS n FROM catalog_article_index_pages p JOIN source_snapshots s USING(source_snapshot_id) WHERE p.catalog_provider_scope_id=%s AND p.generation=0 AND p.complete AND s.adapter_name='banktwo'",
            (scope["catalog_provider_scope_id"],),
        ).fetchone()["n"] == (0 if completion == "no_match" else 1)
        assert conn.execute(
            "SELECT count(*) AS n FROM canonical_articles a JOIN source_snapshots s ON s.source_snapshot_id=a.descriptor_source_snapshot_id WHERE a.provider_slug='banktwo' AND a.last_seen_catalog_generation=0 AND s.adapter_name='banktwo'"
        ).fetchone()["n"] == (1 if completion == "populated" else 0)


def test_bankone_success_cannot_hide_banktwo_failure(fresh_database, capture_fixture):
    from autodata_ingestion.catalog_coverage import read_catalog_coverage

    repo = fresh_database()
    capture_fixture.servers["bankone"].pages = [page("one")]
    capture_fixture.servers["banktwo"].error = 503
    vehicle = run_catalog(repo, capture_fixture)
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None
    )
    assert [r["source_article_ref"] for r in state["items"]] == ["one"]
    assert state["coverage"]["bankone"]["status"] == "complete"
    assert state["coverage"]["banktwo"]["status"] == "failed"
    assert state["complete"] is False
    assert not any(
        "/resources/" in call
        for p in ("bankone", "banktwo")
        for call in capture_fixture.calls(p)
    )


@pytest.mark.parametrize("banktwo_empty", [False, True])
def test_both_banks_are_required_for_complete_union(
    fresh_database, capture_fixture, banktwo_empty
):
    from autodata_ingestion.catalog_coverage import read_catalog_coverage

    repo = fresh_database()
    capture_fixture.servers["bankone"].pages = [page("same")]
    capture_fixture.servers["banktwo"].pages = (
        [{"complete": True, "articles": []}] if banktwo_empty else [page("same")]
    )
    vehicle = run_catalog(repo, capture_fixture)
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None
    )
    assert state["complete"] is True
    assert len(state["items"]) == (1 if banktwo_empty else 2)
    with repo.connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM catalog_article_index_pages"
            ).fetchone()["n"]
            == 2
        )


def test_partial_scan_cannot_retire_previous_rows(fresh_database, capture_fixture):
    from autodata_ingestion.catalog_coverage import (
        run_catalog_index_job,
        read_catalog_coverage,
        refresh_catalog_jobs,
    )

    repo = fresh_database()
    capture_fixture.servers["bankone"].pages = [page("old")]
    vehicle = run_catalog(repo, capture_fixture)
    refresh_catalog_jobs(
        repo,
        vehicle_id=vehicle,
        vehicle_configuration_id=None,
        actor="fixture",
        reason="rescan",
    )
    capture_fixture.servers["bankone"].pages = [page("new", False, "0")]
    for i in range(2):
        lease = claim_source_job(repo, worker_id=uuid.uuid4())
        if lease:
            run_catalog_index_job(
                repo,
                lease,
                registry=capture_fixture.registry,
                object_store=capture_fixture.objects,
            )
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None
    )
    assert {"old", "new"} <= {r["source_article_ref"] for r in state["items"]}
    assert state["coverage"]["bankone"]["status"] == "partial"


@pytest.mark.parametrize(
    "candidates,status",
    [
        ([], "complete"),
        (
            [
                {"opaque_ref": "v1", "label": "One", "confidence": 1},
                {"opaque_ref": "v2", "label": "Two", "confidence": 1},
            ],
            "needs_review",
        ),
    ],
)
def test_resolution_empty_and_ambiguity_are_distinct(
    fresh_database, capture_fixture, candidates, status
):
    from autodata_ingestion.catalog_coverage import read_catalog_coverage

    repo = fresh_database()
    capture_fixture.servers["banktwo"].candidates = candidates
    vehicle = run_catalog(repo, capture_fixture)
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None
    )
    assert state["coverage"]["banktwo"]["status"] == status
    assert not any("/articles" in call for call in capture_fixture.calls("banktwo"))


@pytest.mark.parametrize("case", [
    "exact", "no_observation", "rejected", "wrong_engine", "wrong_drivetrain",
    "wrong_market", "partial", "competing_unbound",
])
def test_banktwo_catalog_recovers_only_an_exact_retained_configuration(
    fresh_database, capture_fixture, monkeypatch, case,
):
    from urllib.parse import parse_qs, unquote, urlsplit
    from psycopg.types.json import Jsonb
    from lifecycle_support import seed_configuration
    from autodata_ingestion.catalog_coverage import (
        ensure_article_catalog_jobs, read_catalog_coverage, run_catalog_index_job,
    )

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    ref = "vehicle:exact-1.2"
    configuration = seed_configuration(repo, vehicle, engine_displacement_l=1.2)
    with repo.connect() as conn:
        conn.execute("UPDATE vehicles SET model='Car Fwd' WHERE vehicle_id=%s", (vehicle,))
        if case != "no_observation":
            conn.execute(
                """INSERT INTO vehicle_identity_observations
                    (observation_key,vehicle_id,vehicle_identity_base_id,vehicle_configuration_id,
                     source_snapshot_id,extraction_evidence_id,source_locator,evidence_locator,
                     evidence_confidence,reviewer_state,raw_observation,canonical_observation,resolution_status)
                    SELECT %s,vehicle_id,vehicle_identity_base_id,vehicle_configuration_id,
                         source_snapshot_id,extraction_evidence_id,'fixture','fixture',1,'pending',%s,%s,'matched'
                    FROM vehicle_configurations WHERE vehicle_configuration_id=%s""",
                (uuid.uuid4().hex, Jsonb({"provider_mappings": [
                    {"provider": "autoapitwo", "entity_type": "car", "provider_id": ref},
                ]}), Jsonb({"region": "US"}), configuration),
            )
        if case == "rejected":
            conn.execute(
                """INSERT INTO vehicle_provider_mappings
                    (mapping_key,vehicle_id,vehicle_configuration_id,provider,entity_type,provider_id,
                     source_snapshot_id,extraction_evidence_id,source_locator,evidence_locator,
                     evidence_confidence,mapping_status)
                    SELECT %s,vehicle_id,vehicle_configuration_id,'banktwo','car',%s,
                         source_snapshot_id,extraction_evidence_id,'fixture','fixture',1,'rejected'
                    FROM vehicle_configurations WHERE vehicle_configuration_id=%s""",
                (uuid.uuid4().hex, ref, configuration),
            )

    server = capture_fixture.servers["banktwo"]
    server.candidates = []
    server.pages = [page("exact-index-entry")]
    original_response = server.response
    row = dict(
        opaque_ref=ref, label="L3-1.2L Turbo", year=2024,
        make="Example", model="Car FWD", configuration="L3-1.2L Turbo",
    )
    if case == "wrong_engine":
        row["engine"] = "L3-1.3L Turbo"
    if case == "wrong_drivetrain":
        row["drivetrain"] = "AWD"
    if case == "wrong_market":
        row["region"] = "CA"
    other_configuration = row["configuration"] if case == "competing_unbound" else "L3-1.3L Turbo"

    def response(path, request_payload=None):
        parsed = urlsplit(path)
        if parsed.path != "/v1/catalog/configurations":
            return original_response(path, request_payload)
        assert parse_qs(parsed.query) == {"year": ["2024"], "make": ["Example"], "model": ["Car Fwd"]}
        server.calls.append(path)
        return 200, server.envelope(
            scope="configurations", complete=case != "partial",
            next_cursor="next" if case == "partial" else None,
            items=[row, {**row, "opaque_ref": "vehicle:other",
                         "label": other_configuration, "configuration": other_configuration}],
        )

    monkeypatch.setattr(server, "response", response)
    ensure_article_catalog_jobs(repo, vehicle_id=vehicle, vehicle_configuration_id=configuration)
    with repo.connect() as conn:
        job = conn.execute(
            "SELECT source_fetch_job_id FROM source_fetch_jobs WHERE provider_slug='banktwo'"
        ).fetchone()["source_fetch_job_id"]
    lease = claim_source_job(repo, worker_id=uuid.uuid4(), job_id=job)
    run_catalog_index_job(repo, lease, registry=capture_fixture.registry, object_store=capture_fixture.objects)
    state = read_catalog_coverage(repo, vehicle_id=vehicle, vehicle_configuration_id=configuration)
    banktwo = state["coverage"]["banktwo"]
    assert banktwo["status"] == "complete"
    assert len(server.resolution_requests) == 1
    assert any(path.startswith("/v1/catalog/configurations?") for path in server.calls) == (
        case not in {"no_observation", "rejected"}
    )
    if case in {"exact", "competing_unbound"}:
        assert banktwo["source_vehicle_ref"] == ref
        assert banktwo["row_count"] == 1
        assert [item["source_article_ref"] for item in state["items"]] == ["exact-index-entry"]
        assert any(unquote(path).endswith(f"/{ref}/articles") for path in server.calls)
        assert not any(unquote(path).endswith("/vehicle:other/articles") for path in server.calls)
        with repo.connect() as conn:
            snapshot = conn.execute(
                "SELECT object_key FROM source_snapshots WHERE source_snapshot_id=%s",
                (banktwo["resolution_source_snapshot_id"],),
            ).fetchone()
        assert b'"scope": "configurations"' in capture_fixture.objects.data[snapshot["object_key"]][0]
    else:
        assert banktwo["error_code"] == "NO_MATCHING_SOURCE_VEHICLE"
        assert not any(path.endswith("/articles") for path in server.calls)


@pytest.mark.parametrize("case", ["absent", "present", "wrong_year", "wrong_make", "interrupted", "throttled"])
def test_trim_resolution_requires_complete_matching_model_roster(fresh_database, capture_fixture, monkeypatch, case):
    import json
    from urllib.parse import parse_qs, urlsplit

    from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs, run_catalog_index_job
    from lifecycle_support import seed_configuration

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    configuration = seed_configuration(repo, vehicle, engine_displacement_l=1.4)
    with repo.connect() as conn:
        conn.execute("UPDATE vehicle_configurations SET trim='POP' WHERE vehicle_configuration_id=%s", (configuration,))
        conn.execute("UPDATE vehicles SET model='500 Ff' WHERE vehicle_id=%s", (vehicle,))

    server = capture_fixture.servers["banktwo"]

    def respond(path, request_payload=None):
        parsed = urlsplit(path)
        server.calls.append(parsed.path)
        if parsed.path == "/v1/vehicle-resolutions":
            return (429 if case == "throttled" else 503), {}
        if parsed.path == "/v1/catalog/makes":
            make = {"opaque_ref": "make", "label": "Example", "make": "Example", "year": 2024}
            return 200, server.envelope(scope="makes", complete=True, items=[make])
        if parsed.path == "/v1/catalog/models":
            second = "cursor" in parse_qs(parsed.query)
            if second and case == "interrupted":
                return 503, {}
            model = "500 (FF)" if case == "present" else "Other"
            item = {"opaque_ref": "model", "label": model, "model": model if second else "500",
                    "make": "Different" if second and case == "wrong_make" else "Example",
                    "year": 2023 if second and case == "wrong_year" else 2024}
            return 200, server.envelope(scope="models", complete=second, next_cursor=None if second else "page-2",
                                        items=[item])
        return 404, {}

    monkeypatch.setattr(server, "response", respond)
    ensure_article_catalog_jobs(repo, vehicle_id=vehicle, vehicle_configuration_id=configuration)
    with repo.connect() as conn:
        job = conn.execute("SELECT source_fetch_job_id FROM source_fetch_jobs WHERE provider_slug='banktwo'").fetchone()
    lease = claim_source_job(repo, worker_id=uuid.uuid4(), job_id=job["source_fetch_job_id"])
    run_catalog_index_job(repo, lease, registry=capture_fixture.registry, object_store=capture_fixture.objects)
    with repo.connect() as conn:
        scope = conn.execute("""SELECT s.status, s.error_code, s.row_count, s.source_vehicle_ref, evidence.object_key
            FROM catalog_article_provider_scopes s LEFT JOIN source_snapshots evidence
              ON evidence.source_snapshot_id=s.resolution_source_snapshot_id
            WHERE s.provider_slug='banktwo'""").fetchone()
        assert scope["row_count"] == 0 and not scope["source_vehicle_ref"]
        assert not any(path.endswith("/articles") for path in server.calls)
        if case == "absent":
            assert (scope["status"], scope["error_code"]) == ("complete", "NO_MATCHING_SOURCE_VEHICLE")
            proof = json.loads(capture_fixture.objects.data[scope["object_key"]][0])
            assert proof["missing_value"] == "500 Ff" and proof["missing_field"] == "model"
            assert proof["parent_selector"] == {"year": 2024, "make": "Example"}
            assert len(proof["pages"]) == 2
            for entry in proof["pages"]:
                assert conn.execute("SELECT 1 FROM source_snapshots WHERE object_key=%s", (entry["object_key"],)).fetchone()
        else:
            assert scope["status"] == "failed" and scope["object_key"] is None
            assert scope["error_code"] == ("RATE_LIMITED" if case == "throttled" else "UPSTREAM_UNAVAILABLE")
            if case == "throttled":
                assert server.calls == ["/v1/vehicle-resolutions"]


def test_scoped_refresh_keeps_the_other_suppliers_completed_index(fresh_database, capture_fixture):
    from autodata_ingestion.catalog_coverage import read_catalog_coverage, refresh_catalog_jobs

    repo = fresh_database()
    capture_fixture.servers["bankone"].pages = [page("retained")]
    capture_fixture.servers["banktwo"].candidates = []
    vehicle = run_catalog(repo, capture_fixture)
    jobs = refresh_catalog_jobs(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None,
        actor="fixture", reason="confirm a retained match", provider="banktwo",
    )
    assert len(jobs) == 1
    state = read_catalog_coverage(repo, vehicle_id=vehicle, vehicle_configuration_id=None)
    assert state["coverage"]["banktwo"]["generation"] == 1
    assert state["coverage"]["banktwo"]["status"] == "pending"
    assert state["coverage"]["bankone"]["generation"] == 0
    assert state["coverage"]["bankone"]["status"] == "complete"
    assert [item["source_article_ref"] for item in state["items"]] == ["retained"]


def test_unconfigured_bank_is_not_empty_success(fresh_database, capture_fixture):
    from autodata_ingestion.catalog_coverage import (
        ensure_article_catalog_jobs,
        run_catalog_index_job,
        read_catalog_coverage,
    )

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    ensure_article_catalog_jobs(repo, vehicle_id=vehicle, vehicle_configuration_id=None)
    for i in range(2):
        run_catalog_index_job(
            repo,
            claim_source_job(repo, worker_id=uuid.uuid4()),
            registry={"bankone": capture_fixture.registry["bankone"]},
            object_store=capture_fixture.objects,
        )
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None
    )
    assert state["coverage"]["banktwo"]["status"] == "not_configured"
    assert state["complete"] is False


@pytest.mark.parametrize("conflict", [False, True])
def test_references_within_one_page_keep_the_first_position_and_descriptor(
    fresh_database, capture_fixture, conflict
):
    from autodata_ingestion.catalog_coverage import read_catalog_coverage

    repo = fresh_database()
    first = page("same", title="First")
    rows = first["articles"]
    rows.append({**rows[0], "resource_ref": "other"} if conflict else dict(rows[0]))
    rows.extend(page("unique", title="Third")["articles"])
    capture_fixture.servers["bankone"].pages = [first]
    vehicle = run_catalog(repo, capture_fixture)
    state = read_catalog_coverage(repo, vehicle_id=vehicle, vehicle_configuration_id=None)
    bank = state["coverage"]["bankone"]
    assert bank["status"] == ("needs_review" if conflict else "complete")
    if conflict:
        assert bank["error_code"] == "CONFLICTING_DESCRIPTOR"
    with repo.connect() as conn:
        stored = conn.execute(
            """SELECT title,source_sort_order,descriptor->>'resource_ref' AS resource
            FROM canonical_articles WHERE vehicle_id=%s AND provider_slug='bankone'
            ORDER BY source_sort_order""",
            (vehicle,),
        ).fetchall()
    assert stored == [
        {"title": "First", "source_sort_order": 0, "resource": "body"},
        {"title": "Third", "source_sort_order": 2, "resource": "body"},
    ]


def test_conflicting_descriptor_requires_review_and_preserves_rows(
    fresh_database, capture_fixture
):
    from autodata_ingestion.catalog_coverage import read_catalog_coverage

    repo = fresh_database()
    capture_fixture.servers["bankone"].pages = [
        page("same", False, "1", "First"),
        page("same", True, None, "Second"),
    ]
    vehicle = run_catalog(repo, capture_fixture)
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None
    )
    assert state["coverage"]["bankone"]["status"] == "needs_review"
    assert state["coverage"]["bankone"]["error_code"] == "CONFLICTING_DESCRIPTOR"
    assert [r["title"] for r in state["items"]] == ["First"]


def test_ambiguous_resolution_retains_exact_evidence(fresh_database, capture_fixture):
    from autodata_ingestion.catalog_coverage import read_catalog_coverage

    repo = fresh_database()
    capture_fixture.servers["banktwo"].candidates = [
        {"opaque_ref": "one", "label": "One", "confidence": 1},
        {"opaque_ref": "two", "label": "Two", "confidence": 1},
    ]
    vehicle = run_catalog(repo, capture_fixture)
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=None
    )
    assert state["coverage"]["banktwo"]["resolution_source_snapshot_id"] is not None


@pytest.mark.parametrize("base_region", ["US", "CA"])
def test_configuration_resolution_sends_human_selector_in_exact_scope(
    fresh_database, capture_fixture, base_region
):
    from lifecycle_support import seed_configuration
    from autodata_ingestion.catalog_coverage import (
        ensure_article_catalog_jobs,
        run_catalog_index_job,
        read_catalog_coverage,
    )

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    configuration = seed_configuration(repo, vehicle)
    with repo.connect() as conn:
        conn.execute(
            "UPDATE vehicle_configurations SET trim='Touring',engine_displacement_l=2.0 WHERE vehicle_configuration_id=%s",
            (configuration,),
        )
        conn.execute(
            "UPDATE vehicle_identity_bases SET drivetrain='AWD',region=%s WHERE vehicle_id=%s",
            (base_region, vehicle),
        )
    ensure_article_catalog_jobs(
        repo, vehicle_id=vehicle, vehicle_configuration_id=configuration
    )
    for _ in range(2):
        run_catalog_index_job(
            repo,
            claim_source_job(repo, worker_id=uuid.uuid4()),
            registry=capture_fixture.registry,
            object_store=capture_fixture.objects,
        )
    expected = {
        "year": 2024,
        "make": "Example",
        "model": "Car",
        "region": base_region,
        "configuration": "Touring 2.0L AWD",
    }
    for provider in ("bankone", "banktwo"):
        assert capture_fixture.servers[provider].resolution_requests == [expected]
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=configuration
    )
    assert state["complete"] is True
    assert all(
        scope["vehicle_configuration_id"] == configuration
        for scope in state["coverage"].values()
    )


@pytest.mark.parametrize(
    "case,variant,label,can_bind",
    [
        ("exact_market", "CNG", "2020 Chevrolet Express 4500 V8-6.0L CNG", True),
        ("unspecified_market", "CNG", "V8-6.0L CNG", False),
        ("wrong_market", "CNG", "V8-6.0L CNG", False),
        ("other_reference", "CNG", "V8-6.0L CNG", False),
        ("other_provider", "CNG", "V8-6.0L CNG", False),
        ("untrusted", "CNG", "V8-6.0L CNG", False),
        ("review_rejected", "CNG", "V8-6.0L CNG", False),
        ("adapter_review_rejected", "CNG", "V8-6.0L CNG", False),
        ("no_variant", "CNG", "V8-6.0L", False),
        ("different_variant", "CNG", "V8-6.0L LPG", False),
        ("missing_displacement", "CNG", "CNG", False),
        ("different_displacement", "CNG", "V8-5.3L CNG", False),
        ("legacy_cannot_infer_fuel", None, "V8-6.0L CNG", False),
        ("legacy_ambiguous_fuels", None, "V8-6.0L CNG/LPG", False),
        ("legacy_generic_candidate", None, "V8-6.0L", True),
        ("verified_mapping", "CNG", "Fixture car", True),
    ],
)
def test_scoped_configuration_binding_requires_exact_source_evidence(
    fresh_database, capture_fixture, case, variant, label, can_bind
):
    from psycopg.types.json import Jsonb
    from lifecycle_support import seed_configuration
    from autodata_ingestion.article_lifecycle import _capture_context
    from autodata_ingestion.catalog_coverage import (
        ensure_article_catalog_jobs,
        read_catalog_coverage,
        run_catalog_index_job,
    )
    from autodata_ingestion.source_job_persistence import ensure_article_job

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    configuration = seed_configuration(repo, vehicle)
    ref = "vehicle:fixture"
    provider = "banktwo"
    server = capture_fixture.servers[provider]
    server.candidates = [{"opaque_ref": ref, "label": label, "confidence": 1}]
    server.pages = [page("pump")]
    canonical = {"engine_variant": variant, "region": "US"}
    if case != "untrusted":
        canonical["engine_variant_market_verified"] = True
    mapping = {
        "provider": "autoapitwo",
        "source_provider": "bankone" if case == "other_provider" else provider,
        "provider_id": "vehicle:other" if case == "other_reference" else ref,
        "source_uri": "fixture://catalog/configurations",
        "source_version": "fixture-v1",
    }
    if case != "unspecified_market":
        mapping["source_region"] = "CA" if case == "wrong_market" else "US"

    with repo.connect() as conn:
        conn.execute(
            "UPDATE vehicle_configurations SET engine_displacement_l=6,engine_variant=%s WHERE vehicle_configuration_id=%s",
            (variant, configuration),
        )
        conn.execute(
            """INSERT INTO vehicle_identity_observations
                (observation_key,vehicle_id,vehicle_identity_base_id,vehicle_configuration_id,
                 source_snapshot_id,extraction_evidence_id,source_locator,evidence_locator,
                 evidence_confidence,reviewer_state,raw_observation,canonical_observation,resolution_status)
                SELECT %s,vehicle_id,vehicle_identity_base_id,vehicle_configuration_id,
                    source_snapshot_id,extraction_evidence_id,'fixture','fixture',1,'pending',%s,%s,'matched'
                FROM vehicle_configurations WHERE vehicle_configuration_id=%s""",
            (uuid.uuid4().hex, Jsonb({"provider_mappings": [mapping]}), Jsonb(canonical), configuration),
        )
        if case in ("review_rejected", "adapter_review_rejected", "verified_mapping"):
            conn.execute(
                """INSERT INTO vehicle_provider_mappings
                    (mapping_key,vehicle_id,vehicle_configuration_id,provider,entity_type,provider_id,
                     source_snapshot_id,extraction_evidence_id,source_locator,evidence_locator,
                     evidence_confidence,mapping_status)
                    SELECT %s,vehicle_id,vehicle_configuration_id,%s,'car',%s,
                        source_snapshot_id,extraction_evidence_id,'fixture','fixture',1,%s
                    FROM vehicle_configurations WHERE vehicle_configuration_id=%s""",
                (uuid.uuid4().hex, mapping["provider"] if case == "adapter_review_rejected" else provider, ref,
                 "verified" if case == "verified_mapping" else "rejected", configuration),
            )

    ensure_article_catalog_jobs(repo, vehicle_id=vehicle, vehicle_configuration_id=configuration)
    with repo.connect() as conn:
        index_job = conn.execute(
            "SELECT source_fetch_job_id FROM source_fetch_jobs WHERE provider_slug=%s",
            (provider,),
        ).fetchone()["source_fetch_job_id"]
    lease = claim_source_job(repo, worker_id=uuid.uuid4(), job_id=index_job)
    run_catalog_index_job(
        repo, lease, registry=capture_fixture.registry, object_store=capture_fixture.objects
    )
    expected_selector = {
        "year": 2024,
        "make": "Example",
        "model": "Car",
        "region": "US",
        "configuration": f"6.0L {variant}" if variant else "6.0L",
    }
    assert server.resolution_requests == ([] if case == "verified_mapping" else [expected_selector])
    assert any(call.endswith("/articles") for call in server.calls) is can_bind

    state = read_catalog_coverage(repo, vehicle_id=vehicle, vehicle_configuration_id=configuration)
    provider_state = state["coverage"][provider]
    assert provider_state["status"] == ("complete" if can_bind else "needs_review")
    assert provider_state["error_code"] == (None if can_bind else "UNRESOLVED_CONFIGURATION")
    assert provider_state["resolution_source_snapshot_id"] is not None
    with repo.connect() as conn:
        articles = conn.execute(
            "SELECT * FROM canonical_articles WHERE vehicle_configuration_id=%s",
            (configuration,),
        ).fetchall()
    assert len(articles) == int(can_bind)
    if can_bind:
        article = articles[0]
        assert article["source_vehicle_ref"] == ref
        job = ensure_article_job(
            repo, article["canonical_article_id"],
            normalization_version=article["target_normalization_version"],
            rewrite_profile_version=article["target_rewrite_profile_version"],
        )
        capture_lease = claim_source_job(repo, worker_id=uuid.uuid4(), job_id=job.job_id)
        context = _capture_context(repo, capture_lease)
        assert context.key.vehicle_configuration_id == configuration
        assert context.vehicle["configuration"] == expected_selector["configuration"]
        assert context.vehicle["region"] == expected_selector["region"]
        assert context.vehicle.get("engine_variant") == variant


@pytest.mark.parametrize("verified_mapping", [False, True])
def test_configuration_without_selector_is_never_widened(
    fresh_database, capture_fixture, verified_mapping
):
    from lifecycle_support import seed_configuration
    from autodata_ingestion.catalog_coverage import (
        ensure_article_catalog_jobs,
        run_catalog_index_job,
        read_catalog_coverage,
    )

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    configuration = seed_configuration(repo, vehicle)
    if verified_mapping:
        with repo.connect() as conn:
            for provider in ("bankone", "banktwo"):
                conn.execute(
                    """INSERT INTO vehicle_provider_mappings(mapping_key,vehicle_id,vehicle_configuration_id,provider,entity_type,provider_id,source_snapshot_id,extraction_evidence_id,source_locator,evidence_locator,evidence_confidence,mapping_status)
                    SELECT %s,vehicle_id,vehicle_configuration_id,%s,'car','vehicle:fixture',source_snapshot_id,extraction_evidence_id,'fixture','fixture',1,'verified'
                    FROM vehicle_configurations WHERE vehicle_configuration_id=%s""",
                    (uuid.uuid4().hex, provider, configuration),
                )
    ensure_article_catalog_jobs(
        repo, vehicle_id=vehicle, vehicle_configuration_id=configuration
    )
    for _ in range(2):
        run_catalog_index_job(
            repo,
            claim_source_job(repo, worker_id=uuid.uuid4()),
            registry=capture_fixture.registry,
            object_store=capture_fixture.objects,
        )
    state = read_catalog_coverage(
        repo, vehicle_id=vehicle, vehicle_configuration_id=configuration
    )
    for provider in ("bankone", "banktwo"):
        assert capture_fixture.servers[provider].resolution_requests == []
        assert state["coverage"][provider]["status"] == (
            "complete" if verified_mapping else "needs_review"
        )
        if not verified_mapping:
            assert capture_fixture.calls(provider) == []
            assert (
                state["coverage"][provider]["error_code"] == "UNRESOLVED_CONFIGURATION"
            )


@pytest.mark.parametrize('state,eligible', [
    ('pending', True), ('failed_due', True), ('failed_future', False),
    ('pending_exhausted', False), ('processing_expired', True),
    ('processing_exhausted', True), ('processing_live', False),
    ('completed', False), ('dead_letter', False), ('needs_review', False),
    ('stale_generation', False), ('no_current_job', False),
])
def test_catalog_consumer_real_eligibility(fresh_database, state, eligible):
    from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs
    from autodata_ingestion.catalog_index_worker import select_next_catalog_job

    repo = fresh_database()
    ensure_article_catalog_jobs(repo, vehicle_id=seed_vehicle(repo), vehicle_configuration_id=None)
    with repo.connect() as conn:
        jobs = conn.execute('SELECT * FROM source_fetch_jobs ORDER BY created_at,source_fetch_job_id').fetchall()
        first, other = jobs
        conn.execute("UPDATE source_fetch_jobs SET status='completed' WHERE source_fetch_job_id=%s", (other['source_fetch_job_id'],))
        job_id = first['source_fetch_job_id']
        if state.startswith('processing'):
            expiry = "interval '1 hour'" if state == 'processing_live' else "interval '-1 hour'"
            conn.execute("""UPDATE source_fetch_jobs SET status='processing',lease_owner=%s,
                lease_token=1,heartbeat_at=clock_timestamp(),lease_expires_at=clock_timestamp()+""" + expiry + """,
                retry_count=%s WHERE source_fetch_job_id=%s""",
                (uuid.uuid4(), 3 if state == 'processing_exhausted' else 1, job_id))
        elif state.startswith('failed'):
            delay = 3600 if state == 'failed_future' else -3600
            conn.execute("UPDATE source_fetch_jobs SET status='failed',next_attempt_at=clock_timestamp()+make_interval(secs=>%s) WHERE source_fetch_job_id=%s", (delay, job_id))
        elif state == 'pending_exhausted':
            conn.execute('UPDATE source_fetch_jobs SET retry_count=max_attempts WHERE source_fetch_job_id=%s', (job_id,))
        elif state == 'stale_generation':
            conn.execute('UPDATE catalog_article_provider_scopes SET generation=generation+1 WHERE current_job_id=%s', (job_id,))
        elif state == 'no_current_job':
            conn.execute('UPDATE catalog_article_provider_scopes SET current_job_id=NULL WHERE current_job_id=%s', (job_id,))
        else:
            conn.execute('UPDATE source_fetch_jobs SET status=%s WHERE source_fetch_job_id=%s', (state, job_id))
    assert select_next_catalog_job(repo) == (job_id if eligible else None)


def test_catalog_consumer_preserves_earlier_article_jobs_and_attempts(fresh_database, capture_fixture):
    from autodata_ingestion.article_lifecycle_types import ArticleKey
    from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs, read_catalog_coverage
    from autodata_ingestion.catalog_index_worker import dispatch_next
    from lifecycle_support import insert_descriptor
    from autodata_ingestion.source_job_persistence import ensure_article_job

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    # A generic claim would choose pending article work or sweep exhausted articles.
    for index, status in enumerate(('pending', 'processing', 'processing')):
        article = insert_descriptor(repo, ArticleKey('bankone', vehicle, None, 'fixture-car', f'article-{index}'))
        result = ensure_article_job(repo, article, normalization_version='ordered-article-v1', rewrite_profile_version='technical-prose-v1')
        with repo.connect() as conn:
            conn.execute("UPDATE source_fetch_jobs SET created_at=clock_timestamp()-interval '2 days',checkpoint='{}' WHERE source_fetch_job_id=%s", (result.job_id,))
            if status == 'processing':
                conn.execute("""UPDATE source_fetch_jobs SET status='processing',retry_count=%s,
                    lease_owner=%s,lease_token=1,heartbeat_at=clock_timestamp()-interval '1 hour',
                    lease_expires_at=clock_timestamp()-interval '1 hour' WHERE source_fetch_job_id=%s""",
                    (1 if index == 1 else 3, uuid.uuid4(), result.job_id))
    ensure_article_catalog_jobs(repo, vehicle_id=vehicle, vehicle_configuration_id=None)
    with repo.connect() as conn:
        before = conn.execute("SELECT * FROM source_fetch_jobs WHERE job_kind='article' ORDER BY source_fetch_job_id").fetchall()
        attempts_before = conn.execute('SELECT * FROM canonical_article_rewrite_attempts').fetchall()
    for provider in ('bankone', 'banktwo'):
        capture_fixture.servers[provider].pages = [page(provider)]
    for _ in range(2):
        assert dispatch_next(repo, worker_id=uuid.uuid4(), registry=capture_fixture.registry, object_store=capture_fixture.objects)
    assert not dispatch_next(repo, worker_id=uuid.uuid4(), registry=capture_fixture.registry, object_store=capture_fixture.objects)
    coverage = read_catalog_coverage(repo, vehicle_id=vehicle, vehicle_configuration_id=None)
    assert coverage['complete']
    assert {'bankone', 'banktwo'} <= {row['source_article_ref'] for row in coverage['items']}
    with repo.connect() as conn:
        assert conn.execute("SELECT * FROM source_fetch_jobs WHERE job_kind='article' ORDER BY source_fetch_job_id").fetchall() == before
        assert conn.execute('SELECT * FROM canonical_article_rewrite_attempts').fetchall() == attempts_before
        assert conn.execute('SELECT count(*) AS n FROM catalog_article_index_pages').fetchone()['n'] == 2
        catalog = conn.execute("SELECT * FROM source_fetch_jobs WHERE job_kind='catalog_index'").fetchall()
        assert all(row['status'] == 'completed' and row['checkpoint'] and row['lease_owner'] is None for row in catalog)
    assert capture_fixture.objects.data
    assert all('/resources/' not in call for provider in ('bankone', 'banktwo') for call in capture_fixture.calls(provider))


def test_catalog_consumer_competing_claim_and_exhaustion_are_exact(fresh_database, monkeypatch):
    from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs
    from autodata_ingestion import catalog_index_worker as consumer
    repo = fresh_database()
    ensure_article_catalog_jobs(repo, vehicle_id=seed_vehicle(repo), vehicle_configuration_id=None)
    selected = consumer.select_next_catalog_job(repo)
    lease = claim_source_job(repo, worker_id=uuid.uuid4(), job_id=selected)
    assert lease.job_id == selected
    # A consumer which already selected the same UUID loses claim without a fallback.
    monkeypatch.setattr(consumer, 'select_next_catalog_job', lambda _: selected)
    assert not consumer.dispatch_next(repo, worker_id=uuid.uuid4(), registry={}, object_store=None)
    with repo.connect() as conn:
        conn.execute("UPDATE source_fetch_jobs SET retry_count=max_attempts,lease_expires_at=clock_timestamp()-interval '1 second' WHERE source_fetch_job_id=%s", (selected,))
        other_before = conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id<>%s', (selected,)).fetchall()
    assert not consumer.dispatch_next(repo, worker_id=uuid.uuid4(), registry={}, object_store=None)
    with repo.connect() as conn:
        row = conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s', (selected,)).fetchone()
        assert row['status'] == 'dead_letter' and row['error_code'] == 'LEASE_ATTEMPTS_EXHAUSTED'
        assert conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id<>%s', (selected,)).fetchall() == other_before
