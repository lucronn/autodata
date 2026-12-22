"""Exercise exact rollout selection against an isolated database."""

from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from autodata_ingestion.article_lifecycle import run_article_job
from autodata_ingestion.article_lifecycle_store import mark_rewrite_dispatched, prepare_rewrite_attempt, upsert_article_descriptor
from autodata_ingestion.article_lifecycle_types import (
    AUTOMATIC_REWRITE_PROFILE, NORMALIZATION_VERSION, SOURCE_BOUND_CORRECTION_PROFILE,
    ArticleKey, digest_json, transformation_key,
)
from autodata_ingestion import commerce_service, rollout_model_lane
from autodata_ingestion.rollout_model_lane import claim_rollout_model_job
from autodata_ingestion.source_job_persistence import ensure_article_job
from lifecycle_support import fresh_database, seed_configuration, seed_snapshot, seed_vehicle
from test_commerce_simulation import account, call, setup_env
from test_procedure_rewrite_full import document


LIFT_GATE_SOURCE = "The cover protects the drive gear from debris while the lift gate travels through its normal range."


def rollout():
    return {
        "schema": 2, "enabled": True, "rollout_id": str(uuid4()), "source_sha": "a" * 40,
        "cutoff": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
        "max_jobs": 10, "providers": ["bankone", "banktwo"], "reservations": [],
    }


def parked_job(repo, snapshot, *, provider="bankone", admitted=True, source_sha=None, scoped=True,
               source_body="Remove the access cover."):
    vehicle = seed_vehicle(repo)
    configuration = seed_configuration(repo, vehicle, engine_displacement_l=2.0) if scoped else None
    key = ArticleKey(provider, vehicle, configuration, "fixture-vehicle", "fixture-article")
    descriptor = seed_snapshot(repo, f"{vehicle}: descriptor".encode())
    resolution = seed_snapshot(repo, f"{vehicle}: resolution".encode())
    body = seed_snapshot(repo, f"{vehicle}: body".encode())
    article = upsert_article_descriptor(
        repo, key, {"title": "Pump fixture"}, descriptor, 0, rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    )
    job = ensure_article_job(
        repo, article, normalization_version=NORMALIZATION_VERSION,
        rewrite_profile_version=AUTOMATIC_REWRITE_PROFILE,
    ).job_id
    source = uuid4()
    fingerprint = digest_json(str(source))
    paragraphs = (source_body,) if isinstance(source_body, str) else source_body
    normalized = document(*paragraphs)
    source_body = "\n".join(paragraphs)
    marker = {"rollout_id": snapshot["rollout_id"], "source_sha": source_sha or snapshot["source_sha"],
              "cutoff": snapshot["cutoff"], "max_model_attempts": 1}
    checkpoint = {"new_article_rollout": marker, "awaiting_model_configuration": True,
                  "normalized_document": normalized, "normalized_hash": digest_json(normalized)}
    captured_context = {
        "vehicle": {"region": "US"}, "descriptor": {"title": "Pump fixture"},
        "evidence_ids": ["fixture-evidence"],
    }
    with repo.connect() as conn:
        conn.execute("""INSERT INTO catalog_article_provider_scopes(catalog_provider_scope_id,vehicle_id,
            vehicle_configuration_id,scope_key,provider_slug,source_vehicle_ref,resolution_source_snapshot_id,status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,'complete')""",
            (uuid4(), vehicle, configuration, key.scope_key, provider, key.source_vehicle_ref, resolution))
        conn.execute("""INSERT INTO canonical_article_source_revisions(source_revision_id,canonical_article_id,
            source_fingerprint,body_source_snapshot_id,resource_manifest,source_document,source_images,
            source_body,source_steps,projection_status,evidence_manifest,captured_at)
            VALUES (%s,%s,%s,%s,'[]',%s,'[]',%s,'[]','readable','[{}]',clock_timestamp())""",
            (source, article, fingerprint, body, Jsonb(normalized), source_body))
        conn.execute("""INSERT INTO canonical_article_source_observations(source_observation_id,canonical_article_id,
            source_revision_id,source_fetch_job_id,request_generation,body_provider_revision,resource_provenance,
            captured_context,resolution_source_snapshot_id,descriptor_source_snapshot_id,captured_at)
            VALUES (%s,%s,%s,%s,0,'fixture','[]',%s,%s,%s,clock_timestamp())""",
            (uuid4(), article, source, job, Jsonb(captured_context), resolution, descriptor))
        conn.execute("""UPDATE source_fetch_jobs SET source_revision_id=%s,transformation_key=%s,
            status='failed',phase='rewriting',retryable=true,error_code='MODEL_NOT_CONFIGURED',
            max_attempts=1,retry_count=1,lease_token=1,checkpoint=%s WHERE source_fetch_job_id=%s""",
            (source, transformation_key(article, fingerprint, NORMALIZATION_VERSION, AUTOMATIC_REWRITE_PROFILE),
             Jsonb(checkpoint), job))
        conn.execute("UPDATE canonical_articles SET current_source_revision_id=%s WHERE canonical_article_id=%s",
                     (source, article))
    if admitted:
        snapshot["reservations"].append({"job_id": str(job), "reserved_at": datetime.now(timezone.utc).isoformat()})
    return job, resolution


def add_attempt(repo, job, *, lease_token, dispatched_at=None, profile=AUTOMATIC_REWRITE_PROFILE, number=1):
    with repo.connect() as conn:
        conn.execute("""INSERT INTO canonical_article_rewrite_attempts(rewrite_attempt_id,source_fetch_job_id,
            lease_token,attempt_number,provider,model,profile_version,prompt_hash,input_hash,status,dispatched_at)
            VALUES (%s,%s,%s,%s,'inception','fixture',%s,%s,%s,%s,%s)""",
            (uuid4(), job, lease_token, number, profile, "b" * 64, "c" * 64,
             "prepared" if dispatched_at is None else "dispatched", dispatched_at))


def test_rollout_model_lane_claims_only_eligible_retained_source(fresh_database):
    repo = fresh_database()
    snapshot = rollout()
    parked_job(repo, snapshot, admitted=False)
    parked_job(repo, snapshot, source_sha="unknown")
    _, withdrawn = parked_job(repo, snapshot)
    done, _ = parked_job(repo, snapshot, provider="banktwo")
    add_attempt(repo, done, lease_token=1)
    rebound, _ = parked_job(repo, snapshot, source_sha="c" * 40, scoped=False)
    target, _ = parked_job(repo, snapshot, provider="banktwo")
    assert claim_rollout_model_job(repo, {**snapshot, "enabled": False}, worker_id=uuid4()) is None
    assert claim_rollout_model_job(repo, {**snapshot, "schema": 1}, worker_id=uuid4()) is None
    with repo.connect() as conn:
        conn.execute("UPDATE source_snapshots SET takedown_status='takedown' WHERE source_snapshot_id=%s", (withdrawn,))
    claimed = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert claimed.job_id == rebound and claimed.source_revision_id
    assert claimed.checkpoint.get("rollout_model_observation_id")
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()).job_id == target
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


def test_model_claim_leaves_later_jobs_and_articles_unlocked(fresh_database, monkeypatch):
    repo = fresh_database()
    snapshot = rollout()
    first, _ = parked_job(repo, snapshot)
    later, _ = parked_job(repo, snapshot, provider="banktwo")
    allowed = rollout_model_lane._parked_rollout_source_allowed

    def check_lock_scope(cur, row):
        assert row["source_fetch_job_id"] == first
        with repo.connect() as other:
            unlocked = other.execute("""
                SELECT j.source_fetch_job_id FROM source_fetch_jobs j
                JOIN canonical_articles a USING (canonical_article_id)
                WHERE j.source_fetch_job_id IN (%s,%s)
                FOR UPDATE OF j,a SKIP LOCKED
                """, (first, later)).fetchall()
            assert unlocked == [{"source_fetch_job_id": later}]
        return allowed(cur, row)

    monkeypatch.setattr(rollout_model_lane, "_parked_rollout_source_allowed", check_lock_scope)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()).job_id == first


def test_actual_dispatch_fence_counts_rebound_jobs_and_ignores_expired_or_prepared_attempts(fresh_database):
    repo = fresh_database()
    snapshot = rollout()
    rebound, _ = parked_job(repo, snapshot, source_sha="c" * 40)
    now = datetime.now(timezone.utc)
    for lease_token in range(1, 10):
        add_attempt(repo, rebound, lease_token=lease_token, dispatched_at=now)
    add_attempt(repo, rebound, lease_token=10)
    add_attempt(repo, rebound, lease_token=11, dispatched_at=now - timedelta(hours=25))
    target, _ = parked_job(repo, snapshot)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()).job_id == target
    parked_job(repo, snapshot)
    add_attempt(repo, rebound, lease_token=12, dispatched_at=now - timedelta(hours=24) + timedelta(minutes=10))
    waits = []
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4(), on_budget_wait=waits.append) is None
    wait, = waits
    assert 0 < wait <= 600


@pytest.mark.parametrize("resume, http_status, expected", [
    ("cooldown", 429, "MODEL_PAYMENT_REQUIRED"),
    ("new_reply", 401, "MODEL_ACCESS_DENIED"),
    ("new_reply", 404, "MODEL_ACCESS_DENIED"),
])
def test_terra_refusal_parks_both_suppliers_until_recovery(fresh_database, monkeypatch, resume, http_status, expected):
    from io import BytesIO
    from urllib.error import HTTPError
    from autodata_ingestion.openai_terra import OpenAITerraClient

    def refusal(request, timeout):
        body = BytesIO(b'{"error":{"code":"insufficient_quota","message":"private detail"}}')
        raise HTTPError(request.full_url, http_status, "private detail", {}, body)

    repo = fresh_database()
    snapshot = rollout()
    refused, _ = parked_job(repo, snapshot, source_body=LIFT_GATE_SOURCE)
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.job_id == refused
    client = OpenAITerraClient(api_key="fixture", transport=refusal)
    run_article_job(repo, lease, registry={}, object_store=None, model_client=client)
    with repo.connect() as conn:
        row = conn.execute("""SELECT attempt.*, j.checkpoint, j.error_code AS job_error
            FROM canonical_article_rewrite_attempts attempt JOIN source_fetch_jobs j USING(source_fetch_job_id)
            WHERE attempt.source_fetch_job_id=%s""", (refused,)).fetchone()
        assert (row["provider"], row["model"]) == ("openai", "gpt-6.1-terra")
        assert row["error_code"] == row["job_error"] == expected
        assert row["status"] == "failed" and row["response"] is None
        failure = row["checkpoint"]["rewrite_failure"]
        assert failure["diagnostics"]["http_status"] == http_status
        assert "private detail" not in str(failure)

    # Reservations, release pins and suppliers can change during an outage.
    snapshot = rollout()
    waiting, _ = parked_job(repo, snapshot, provider="banktwo")
    waits = []
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4(), on_budget_wait=waits.append) is None
    wait, = waits
    assert 0 < wait <= 3600
    with repo.connect() as conn:
        job = conn.execute("""SELECT status,lease_token,checkpoint FROM source_fetch_jobs
            WHERE source_fetch_job_id=%s""", (waiting,)).fetchone()
        assert job["status"] == "failed" and job["lease_token"] == 1
        assert job["checkpoint"]["awaiting_model_configuration"]
        assert not conn.execute("""SELECT 1 FROM canonical_article_rewrite_attempts
            WHERE source_fetch_job_id=%s""", (waiting,)).fetchone()
    if resume == "cooldown":
        monkeypatch.setattr(rollout_model_lane, "PAYMENT_REFUSAL_COOLDOWN", timedelta(0))
    else:
        recovered, _ = parked_job(repo, snapshot)
        add_attempt(repo, recovered, lease_token=1, dispatched_at=datetime.now(timezone.utc))
        with repo.connect() as conn:
            conn.execute("""UPDATE canonical_article_rewrite_attempts SET status='succeeded',
                provider='openai',model='gpt-6.1-terra',response='{}',response_hash=%s,completed_at=clock_timestamp()
                WHERE source_fetch_job_id=%s""", (digest_json({}), recovered))
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()).job_id == waiting
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


def test_inception_account_refusal_does_not_pause_terra(fresh_database):
    repo = fresh_database()
    snapshot = rollout()
    previous, _ = parked_job(repo, snapshot)
    add_attempt(repo, previous, lease_token=1, dispatched_at=datetime.now(timezone.utc))
    with repo.connect() as conn:
        conn.execute("""UPDATE canonical_article_rewrite_attempts SET status='failed',
            error_code='MODEL_PAYMENT_REQUIRED',completed_at=clock_timestamp()
            WHERE source_fetch_job_id=%s""", (previous,))
    waiting, _ = parked_job(repo, snapshot)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()).job_id == waiting


def test_rollout_model_lane_rechecks_source_permission_at_dispatch(fresh_database):
    repo = fresh_database()
    snapshot = rollout()
    job, resolution = parked_job(repo, snapshot)
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.job_id == job
    normalized = lease.checkpoint["normalized_document"]
    attempt = prepare_rewrite_attempt(repo, lease, normalized, context={"region": "US"}, model="fixture")
    with repo.connect() as conn:
        conn.execute("UPDATE source_snapshots SET takedown_status='takedown' WHERE source_snapshot_id=%s", (resolution,))
    with pytest.raises(ValueError, match="SOURCE_BOUND_REWRITE_SOURCE_UNAVAILABLE"):
        mark_rewrite_dispatched(repo, lease, attempt)
    with repo.connect() as conn:
        row = conn.execute("SELECT dispatched_at FROM canonical_article_rewrite_attempts WHERE rewrite_attempt_id=%s",
                           (attempt,)).fetchone()
    assert row["dispatched_at"] is None


def test_immutable_first_draft_keeps_the_source_readable_without_booking_a_model_slot(fresh_database):
    from autodata_ingestion.article_lifecycle_store import load_article_state
    from test_procedure_rewrite_full import Draft

    repo = fresh_database()
    snapshot = rollout()
    paragraphs = ("Remove the cover.", "Tighten the bolts to 18 N·m.", "Nut torque: 24 N·m.", "Screw torque: 10 N·m.")
    job, _ = parked_job(repo, snapshot, provider="banktwo", source_body=paragraphs)
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.job_id == job and "universal_extraction" not in lease.checkpoint
    model = Draft({})
    run_article_job(repo, lease, registry={}, object_store=None, model_client=model,
                    model_slot=lambda: pytest.fail("blocked draft entered the model lane"))
    assert model.calls == 0
    with repo.connect() as conn:
        held = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job,)).fetchone()
        assert not conn.execute("SELECT 1 FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s",
                                (job,)).fetchone()
        assert not conn.execute("SELECT 1 FROM canonical_article_revisions WHERE transformation_key=%s",
                                (held["transformation_key"],)).fetchone()
    assert (held["status"], held["phase"], held["error_code"]) == (
        "needs_review", "rewriting", "REWRITE_IMMUTABLE_PROSE",
    )
    assert not held["retryable"]
    assert all(held[key] is None for key in ("lease_owner", "lease_expires_at", "heartbeat_at", "next_attempt_at"))
    checkpoint = held["checkpoint"]
    assert checkpoint["immutable_prose_fields"] == ["system_theory/0/points/1"]
    assert checkpoint["universal_extraction"]["extraction_hash"]
    assert not {"candidate_revision_id", "workshop_quality", "awaiting_model_configuration"} & checkpoint.keys()
    state = load_article_state(repo, held["canonical_article_id"])
    assert state["content_origin"] == "source" and state["availability"] == "available"
    assert state["document"] == document(*paragraphs)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


def test_immutable_prose_hold_requires_the_live_lease_exact_input_and_no_prior_attempt(fresh_database):
    from dataclasses import replace
    from autodata_ingestion.article_lifecycle_store import load_source_revision, save_normalized_input
    from autodata_ingestion.source_job_persistence import LeaseLost, hold_immutable_prose
    from autodata_ingestion.universal_validation import prepare_extraction

    repo = fresh_database()
    snapshot = rollout()
    job, _ = parked_job(repo, snapshot, source_body="Tighten the bolts to 18 N·m.")
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.job_id == job
    source = load_source_revision(repo, lease.source_revision_id)
    doc = lease.checkpoint["normalized_document"]
    normalized = {"normalized_document": doc, "universal_extraction": prepare_extraction(source, doc)}
    save_normalized_input(repo, lease, normalized)
    fields = ["system_theory/0/points/0"]
    with pytest.raises(LeaseLost):
        hold_immutable_prose(repo, replace(lease, token=lease.token - 1), normalized, fields)
    with pytest.raises(LeaseLost):
        hold_immutable_prose(repo, lease, {**normalized, "normalized_document": document("Inspect the seal.")}, fields)
    with pytest.raises(LeaseLost):
        hold_immutable_prose(repo, replace(lease, checkpoint={}), normalized, fields)
    add_attempt(repo, job, lease_token=lease.token)
    assert not hold_immutable_prose(repo, lease, normalized, fields)
    with repo.connect() as conn:
        row = conn.execute("SELECT status,checkpoint FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                           (job,)).fetchone()
    assert row["status"] == "processing" and "immutable_prose_fields" not in row["checkpoint"]


class CopiedFirstDraft:
    _model = "fixture-first-draft"

    def complete_json(self, prompt):
        request = json.loads(prompt)
        return {
            "introduction": "This article describes service information.",
            "replacements": [{
                "block_id": slot["block_id"], "path": slot["path"], "text": slot["text"],
                "action": slot["required_action"], "reason": "",
            } for slot in request["slots"]],
        }


def rejected_first_draft(repo, snapshot):
    job, _ = parked_job(repo, snapshot, provider="banktwo", source_body=LIFT_GATE_SOURCE)
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.job_id == job
    run_article_job(repo, lease, registry={}, object_store=None, model_client=CopiedFirstDraft())
    with repo.connect() as conn:
        result = conn.execute("""SELECT j.source_fetch_job_id,j.source_revision_id,j.canonical_article_id,
                j.error_code,j.status,a.vehicle_configuration_id
            FROM source_fetch_jobs j JOIN canonical_articles a USING (canonical_article_id)
            WHERE j.source_fetch_job_id=%s""", (job,)).fetchone()
    assert (result["status"], result["error_code"]) == ("dead_letter", "REWRITE_UNCHANGED")
    return result


def grant_scope(repo, configuration, monkeypatch):
    setup_env(monkeypatch)
    service = commerce_service.configured_commerce(connection_factory=repo.connect)
    receipt = call(service, "checkouts", {
        **account(repo), "expected_mode": "simulation", "configuration_id": str(configuration),
        "region": "US", "terms_version": commerce_service.TERMS, "idempotency_key": str(uuid4()),
    })
    assert receipt["state"] == "owned"
    return receipt["order_id"]


def rejected_terra_draft(repo, snapshot, source_text, payload):
    from autodata_ingestion.openai_terra import OPENAI_MODEL
    from test_procedure_rewrite_full import Draft

    job, _ = parked_job(repo, snapshot, provider="banktwo", source_body=source_text)
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.job_id == job
    model = Draft(payload)
    model._model = OPENAI_MODEL
    run_article_job(repo, lease, registry={}, object_store=None, model_client=model)
    with repo.connect() as conn:
        return conn.execute("""SELECT j.source_fetch_job_id,j.error_code,j.source_revision_id,
                j.canonical_article_id,a.vehicle_configuration_id
            FROM source_fetch_jobs j JOIN canonical_articles a USING (canonical_article_id)
            WHERE j.source_fetch_job_id=%s""", (job,)).fetchone()


@pytest.mark.parametrize("legacy_extraction", [False, True])
def test_automatic_correction_holds_immutable_prose_before_dispatch(fresh_database, monkeypatch, legacy_extraction):
    from autodata_ingestion.article_lifecycle_store import load_article_state
    from autodata_ingestion.openai_terra import OPENAI_MODEL
    from test_procedure_rewrite_full import Draft, response

    repo = fresh_database()
    snapshot = rollout()
    paragraphs = ("Remove the cover.", "Tighten the bolts to 18 N·m.", "Nut torque: 24 N·m.", "Screw torque: 10 N·m.")
    payload = response("Install the cover.", *paragraphs[1:])
    for row in payload["replacements"][1:]:
        row.update(action="retain", reason="Preserve the torque.")
    # Reproduce a rejected first draft recorded before immutable prose preflight.
    with monkeypatch.context() as legacy:
        legacy.setattr("autodata_ingestion.universal_validation.immutable_prose_fields", lambda *a, **kw: [])
        if legacy_extraction:
            legacy.setattr("autodata_ingestion.universal_validation.prepare_extraction", lambda *a: None)
        prior = rejected_terra_draft(repo, snapshot, paragraphs, payload)
    assert prior["error_code"] == "REWRITE_ACTION_MUTATION"
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.rewrite_profile_version == SOURCE_BOUND_CORRECTION_PROFILE
    assert ("universal_extraction" in lease.checkpoint) != legacy_extraction

    model = Draft({})
    model._model = OPENAI_MODEL
    events = []
    run_article_job(repo, lease, registry={}, object_store=None, model_client=model, hooks=events.append)
    assert model.calls == 0
    assert not {"after_model_dispatch", "after_model_result_commit"} & set(events)
    with repo.connect() as conn:
        held = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()
        assert not conn.execute("SELECT 1 FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s",
                                (lease.job_id,)).fetchone()
        assert not conn.execute("SELECT 1 FROM canonical_article_revisions WHERE transformation_key=%s",
                                (held["transformation_key"],)).fetchone()
    assert (held["status"], held["phase"], held["error_code"]) == (
        "needs_review", "rewriting", "REWRITE_IMMUTABLE_PROSE",
    )
    assert not held["retryable"]
    assert all(held[key] is None for key in ("lease_owner", "lease_expires_at", "heartbeat_at", "next_attempt_at"))
    assert held["checkpoint"]["immutable_prose_fields"] == ["system_theory/0/points/1"]
    assert held["checkpoint"]["universal_extraction"]["extraction_hash"]
    assert held["checkpoint"]["source_bound_rewrite"] == lease.checkpoint["source_bound_rewrite"]
    state = load_article_state(repo, prior["canonical_article_id"])
    assert state["content_origin"] == "source" and state["availability"] == "available"
    assert state["document"] == document(*paragraphs)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


@pytest.mark.parametrize("draft_text, error", [
    ("Install the cover on the pump.", "REWRITE_ACTION_MUTATION"),
    ("", "REWRITE_SLOT_MISMATCH"),
])
def test_automatic_correction_repairs_a_changed_action_or_blank(fresh_database, monkeypatch, draft_text, error):
    from autodata_ingestion.openai_terra import OPENAI_MODEL
    from test_procedure_rewrite_full import Draft, response

    repo = fresh_database()
    snapshot = rollout()
    source_text = "Remove the cover from the pump."
    payload = response(draft_text)
    prior = rejected_terra_draft(repo, snapshot, source_text, payload)
    assert prior["error_code"] == error
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert correction.source_revision_id == prior["source_revision_id"]
    assert correction.rewrite_profile_version == SOURCE_BOUND_CORRECTION_PROFILE
    binding = correction.checkpoint["source_bound_rewrite"]
    assert binding["prior_job_id"] == str(prior["source_fetch_job_id"])
    assert binding["prior_response_hash"] == digest_json(payload)
    assert binding["model_call_budget"] == 2

    wording = "Take the cover off the pump."
    repair = Draft({"rewrites": [{"slot": 1, "candidates": ["Install the cover on the pump.", source_text, wording]}]})
    repair._model = OPENAI_MODEL
    run_article_job(repo, correction, registry={}, object_store=None, model_client=repair)
    assert repair.calls == 1 and repair.prompt["passages"][0]["source"] == source_text
    with repo.connect() as conn:
        published = conn.execute("""SELECT r.canonical_document FROM canonical_articles a
            JOIN canonical_article_revisions r ON r.canonical_article_revision_id=a.current_canonical_revision_id
            WHERE a.canonical_article_id=%s AND r.source_revision_id=%s""",
            (prior["canonical_article_id"], prior["source_revision_id"])).fetchone()
    assert published["canonical_document"]["blocks"][1]["text"] == wording
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


@pytest.mark.parametrize("source_text, change", [
    ("Remove the cover from the pump.", {"path": "/blocks/1/text"}),
    ("Tighten the bolts to 25 Nm.", {}),
    ("Start the engine and allow it to run until the fixture indicator goes off.", {}),
])
def test_automatic_correction_rejects_unbound_or_protected_blanks(fresh_database, monkeypatch, source_text, change):
    from test_procedure_rewrite_full import response

    repo = fresh_database()
    snapshot = rollout()
    payload = response(" ")
    payload["replacements"][0].update(change)
    # These saved blank responses predate the first-draft retention check.
    with monkeypatch.context() as legacy:
        legacy.setattr("autodata_ingestion.universal_validation.immutable_prose_fields", lambda *a, **kw: [])
        prior = rejected_terra_draft(repo, snapshot, source_text, payload)
    assert prior["error_code"] == "REWRITE_SLOT_MISMATCH"
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
    with repo.connect() as conn:
        assert conn.execute("""SELECT count(*) AS total FROM source_fetch_jobs
            WHERE canonical_article_id=%s""", (prior["canonical_article_id"],)).fetchone()["total"] == 1


def test_automatic_correction_admits_once_and_resumes_its_pending_job(fresh_database, monkeypatch):
    repo = fresh_database()
    snapshot = rollout()
    prior = rejected_first_draft(repo, snapshot)
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    # Losing the worker between the schedule commit and the lease leaves one
    # pending correction for the next model lane tick.
    claim = rollout_model_lane.claim_source_job
    monkeypatch.setattr(rollout_model_lane, "claim_source_job", lambda *args, **kwargs: None)
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
    with repo.connect() as conn:
        pending = conn.execute("""SELECT source_fetch_job_id,status FROM source_fetch_jobs
            WHERE canonical_article_id=%s AND rewrite_profile_version=%s""",
            (prior["canonical_article_id"], SOURCE_BOUND_CORRECTION_PROFILE)).fetchone()
    assert pending["status"] == "pending"

    monkeypatch.setattr(rollout_model_lane, "claim_source_job", claim)
    lease = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert lease.job_id == pending["source_fetch_job_id"]
    assert lease.source_revision_id == prior["source_revision_id"]
    assert lease.rewrite_profile_version == SOURCE_BOUND_CORRECTION_PROFILE
    binding = lease.checkpoint["source_bound_rewrite"]
    assert binding["prior_job_id"] == str(prior["source_fetch_job_id"])
    assert binding["model_call_budget"] == 2
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


@pytest.mark.parametrize("revoked", [False, True])
def test_automatic_correction_requires_current_paid_scope(fresh_database, monkeypatch, revoked):
    repo = fresh_database()
    snapshot = rollout()
    prior = rejected_first_draft(repo, snapshot)
    if revoked:
        order_id = grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
        with repo.connect() as conn:
            conn.execute("UPDATE entitlements SET status='revoked' WHERE commerce_order_id=%s", (order_id,))
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
    with repo.connect() as conn:
        assert conn.execute("""SELECT count(*) AS total FROM source_fetch_jobs
            WHERE canonical_article_id=%s""", (prior["canonical_article_id"],)).fetchone()["total"] == 1


def test_automatic_correction_uses_two_slots_in_shared_delivery_window(fresh_database, monkeypatch):
    repo = fresh_database()
    snapshot = rollout()
    prior = rejected_first_draft(repo, snapshot)
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    filler, _ = parked_job(repo, snapshot)
    now = datetime.now(timezone.utc)
    for token in range(1, 9):
        dispatched_at = now - timedelta(hours=24) + timedelta(minutes=10) if token == 8 else now
        add_attempt(repo, filler, lease_token=token, dispatched_at=dispatched_at)
    # Nine of ten deliveries have been spent, leaving no room for both
    # correction rounds. Wake when the earliest delivery leaves the window.
    waits = []
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4(), on_budget_wait=waits.append) is None
    wait, = waits
    assert 0 < wait <= 600
    with repo.connect() as conn:
        conn.execute("""UPDATE canonical_article_rewrite_attempts
            SET dispatched_at=%s WHERE source_fetch_job_id=%s AND lease_token=8""",
            (now - timedelta(hours=25), filler))

    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert correction.source_revision_id == prior["source_revision_id"]
    for number in (1, 2):
        add_attempt(repo, correction.job_id, lease_token=correction.token,
                    dispatched_at=now, profile=SOURCE_BOUND_CORRECTION_PROFILE, number=number)
    parked_job(repo, snapshot)
    # Both corrective deliveries are attributed to the original rollout.
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None


@pytest.mark.parametrize("spent_dispatches", [9, 10])
def test_automatic_correction_finalizes_an_expired_delivery_without_model_budget(
    fresh_database, monkeypatch, spent_dispatches,
):
    repo = fresh_database()
    snapshot = rollout()
    prior = rejected_first_draft(repo, snapshot)
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    filler, _ = parked_job(repo, snapshot)
    now = datetime.now(timezone.utc)
    for token in range(1, 8):
        add_attempt(repo, filler, lease_token=token, dispatched_at=now)
    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert correction.rewrite_profile_version == SOURCE_BOUND_CORRECTION_PROFILE

    class DeliveryInterrupted(Exception):
        pass

    class InterruptedModel:
        _model = "fixture-sentence-correction"

        def complete_json(self, prompt):
            raise DeliveryInterrupted

    with pytest.raises(DeliveryInterrupted):
        run_article_job(repo, correction, registry={}, object_store=None, model_client=InterruptedModel())

    with repo.connect() as conn:
        dispatched, = conn.execute("""SELECT rewrite_attempt_id,dispatched_at,status
            FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s""", (correction.job_id,)).fetchall()
        assert dispatched["status"] == "dispatched" and dispatched["dispatched_at"]
        conn.execute("""UPDATE source_fetch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second'
            WHERE source_fetch_job_id=%s""", (correction.job_id,))
    if spent_dispatches == 10:
        add_attempt(repo, filler, lease_token=8, dispatched_at=now)

    # The first draft, seven filler dispatches, and the interrupted delivery
    # leave at most one slot. Expiring the lease needs no further delivery.
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
    with repo.connect() as conn:
        expired = conn.execute("""SELECT j.status,j.error_code,j.retryable,j.lease_owner,
                j.source_revision_id,a.current_source_revision_id,a.current_canonical_revision_id
            FROM source_fetch_jobs j JOIN canonical_articles a USING (canonical_article_id)
            WHERE j.source_fetch_job_id=%s""", (correction.job_id,)).fetchone()
        attempt, = conn.execute("""SELECT rewrite_attempt_id,dispatched_at,status,error_code
            FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s""", (correction.job_id,)).fetchall()
    assert (expired["status"], expired["error_code"]) == ("dead_letter", "LEASE_ATTEMPTS_EXHAUSTED")
    assert not expired["retryable"] and expired["lease_owner"] is None
    assert expired["source_revision_id"] == expired["current_source_revision_id"] == prior["source_revision_id"]
    assert expired["current_canonical_revision_id"] is None
    assert attempt == {
        **dispatched, "status": "ambiguous", "error_code": "MODEL_DELIVERY_AMBIGUOUS",
    }


def test_automatic_correction_resumes_saved_publication_when_model_budget_is_exhausted(
    fresh_database, monkeypatch,
):
    repo = fresh_database()
    snapshot = rollout()
    prior = rejected_first_draft(repo, snapshot)
    grant_scope(repo, prior["vehicle_configuration_id"], monkeypatch)
    filler, _ = parked_job(repo, snapshot)
    now = datetime.now(timezone.utc)
    for token in range(1, 8):
        add_attempt(repo, filler, lease_token=token, dispatched_at=now)
    correction = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert correction.rewrite_profile_version == SOURCE_BOUND_CORRECTION_PROFILE

    class CorrectedDraft:
        _model = "fixture-sentence-correction"

        def complete_json(self, prompt):
            request = json.loads(prompt)
            if "passages" in request:
                assert request["passages"][0]["source"] == LIFT_GATE_SOURCE
                candidates = [LIFT_GATE_SOURCE] * 3
            else:
                assert request["statements"][0]["statement"] == LIFT_GATE_SOURCE
                wording = "Throughout normal lift gate travel, the cover shields the drive gear against debris."
                candidates = [wording, LIFT_GATE_SOURCE, wording]
            return {"rewrites": [{"slot": 1, "candidates": candidates}]}

    class PublicationInterrupted(Exception):
        pass

    def interrupt_after_correction(phase):
        if phase == "after_model_result_commit":
            raise PublicationInterrupted

    with pytest.raises(PublicationInterrupted):
        run_article_job(repo, correction, registry={}, object_store=None, model_client=CorrectedDraft(),
                        hooks=interrupt_after_correction)
    with repo.connect() as conn:
        staged = conn.execute("""SELECT phase,checkpoint->>'candidate_revision_id' AS candidate
            FROM source_fetch_jobs WHERE source_fetch_job_id=%s""", (correction.job_id,)).fetchone()
        assert staged["phase"] == "publishing" and staged["candidate"]
        assert conn.execute("""SELECT count(*) AS total FROM canonical_article_rewrite_attempts
            WHERE source_fetch_job_id=%s AND dispatched_at IS NOT NULL""",
            (correction.job_id,)).fetchone()["total"] == 2
        conn.execute("""UPDATE source_fetch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second'
            WHERE source_fetch_job_id=%s""", (correction.job_id,))
    parked_job(repo, snapshot)
    resumed = claim_rollout_model_job(repo, snapshot, worker_id=uuid4())
    assert resumed.job_id == correction.job_id and resumed.phase == "validating"

    class UnexpectedModelCall:
        def complete_json(self, prompt):
            raise AssertionError("saved canonical draft must publish without another model dispatch")

    run_article_job(repo, resumed, registry={}, object_store=None, model_client=UnexpectedModelCall())
    with repo.connect() as conn:
        published = conn.execute("""SELECT current_source_revision_id,current_canonical_revision_id::text AS revision
            FROM canonical_articles WHERE canonical_article_id=%s""", (prior["canonical_article_id"],)).fetchone()
    assert published["current_source_revision_id"] == prior["source_revision_id"]
    assert published["revision"] == staged["candidate"]
    assert claim_rollout_model_job(repo, snapshot, worker_id=uuid4()) is None
