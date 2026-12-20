"""Offline byte replay and isolated PostgreSQL source-only acceptance."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4
import json
import time
import pytest
from autodata_ingestion.article_lifecycle_types import ArticleKey, SourceArticleContext
from autodata_ingestion.source_connector_client import SourceEnvelopeV1
from autodata_ingestion.source_article_capture import capture_source_article


XML = '<maintenance_schedule title="Service"><operation id="o" name="Inspect"><component id="c" name="Belt"><notes>Check belt.</notes></component></operation></maintenance_schedule>'


class Objects:
    def __init__(self):
        self.data = {}; self.puts = 0; self.gets = []
    def put_object(self, key, payload, media):
        self.puts += 1; self.data[key] = payload
    def get_object(self, key, *, max_bytes):
        self.gets.append((key, max_bytes))
        payload = self.data[key]
        if len(payload) > max_bytes: raise ValueError("SOURCE_BODY_TOO_LARGE")
        return payload


@pytest.fixture
def saved_source(monkeypatch):
    raw = json.dumps({"_embedded": {"data": {"article": {"content": XML}}}}).encode()
    context = SourceArticleContext(ArticleKey("banktwo", uuid4(), None, "vehicle", "article"),
        {"year": 2024, "make": "Example", "model": "Car"},
        {"title": "Service", "resource_ref": "body"}, uuid4(), uuid4(), ("evidence",))
    envelope = SourceEnvelopeV1("request", "banktwo", "provider-rev", "2026-11-01T00:00:00Z",
        "fixture:body", {"kind": "article", "sha256": sha256(raw).hexdigest(),
                         "media_type": "application/hal+json"}, raw_resource=raw)
    class Client:
        provider = "banktwo"
        def read_resource(self, ref, *, timeout):
            assert ref == "body"; return envelope
    objects = Objects()
    captured = capture_source_article(context, registry={"banktwo": Client()}, object_store=objects)
    objects.puts = 0
    stored = SimpleNamespace(**{**captured.__dict__, "projection_version": "source-projection-v1",
        "source_revision_id": uuid4(), "source_body": XML,
        "source_document": {"blocks": [{"type": "paragraph", "text": XML}]}})
    binding = {**deepcopy(captured.resource_provenance[0]),
        "body_provider_revision": "provider-rev", "resource_provenance": deepcopy(captured.resource_provenance),
        "content_sha256": sha256(raw).hexdigest(), "snapshot_id": captured.body_source_snapshot_id}
    class Repo:
        def connect(self): return self
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self, **kw): return self
        def execute(self, *args): return self
        def fetchone(self): return binding
    from autodata_ingestion import source_revision_reprojection as replay
    monkeypatch.setattr(replay, "load_source_revision", lambda repo, source_id: stored)
    return SimpleNamespace(repo=Repo(), stored=stored, binding=binding, captured=captured, objects=objects,
                           raw=raw, replay=replay)


def test_offline_hal_xml_replay_preserves_all_raw_bindings_without_writes(saved_source):
    f = saved_source
    result = f.replay.reproject_stored_source(f.repo, f.stored.source_revision_id, object_store=f.objects)
    assert result.projection_version == "source-projection-v2"
    assert result.source_body.splitlines() == ["Service", "Inspect (o)", "Belt (c)", "Check belt."]
    for name in ("source_fingerprint", "body_source_snapshot_id", "resource_manifest", "resource_provenance",
                 "evidence_manifest", "captured_at", "context"):
        assert getattr(result, name) == getattr(f.stored, name)
    assert f.objects.puts == 0 and len(f.objects.gets) == 1


@pytest.mark.parametrize("damage", ["extra_manifest", "failed_manifest", "asset_ref", "labor_ref", "image",
    "missing_blob", "bad_hash", "bad_key", "bad_media", "bad_provider", "bad_ref", "bad_snapshot",
    "bad_provenance", "bad_fingerprint", "unknown_version", "oversized"])
def test_offline_replay_fails_closed(saved_source, damage):
    f = saved_source
    if damage == "extra_manifest": f.stored.resource_manifest.append({"role": "asset"})
    elif damage == "failed_manifest": f.stored.resource_manifest[0]["failure_code"] = "NOT_FOUND"
    elif damage in ("asset_ref", "labor_ref"):
        f.stored.context.descriptor["asset_resource_refs" if damage == "asset_ref" else "labor_resource_ref"] = ["extra"] if damage == "asset_ref" else "labor"
    elif damage == "image":
        # Keep every immutable raw binding internally consistent: parsed image is the reason to reject.
        raw = b'<p>Inspect belt.</p><img src="https://fixture.invalid/image">'
        digest = sha256(raw).hexdigest(); key = "sources/" + digest[:16] + "/" + digest
        from autodata_ingestion.source_article_capture import snapshot_id
        from autodata_ingestion.article_lifecycle_types import digest_json
        f.stored.resource_manifest[:] = [{"role": "body", "opaque_ref": "body", "sha256": digest, "media_type": "text/html"}]
        f.binding.update(sha256=digest, content_sha256=digest, object_key=key, media_type="text/html", snapshot_id=snapshot_id(digest))
        f.binding["resource_provenance"][0].update(sha256=digest, object_key=key, media_type="text/html", source_snapshot_id=str(snapshot_id(digest)))
        f.stored.body_source_snapshot_id = snapshot_id(digest)
        f.stored.source_fingerprint = digest_json({"provider": "banktwo", "body_ref": "body", "body_sha256": digest,
            "body_media_type": "text/html", "resource_manifest": f.stored.resource_manifest})
        f.objects.data[key] = raw
    elif damage == "missing_blob": f.objects.data.clear()
    elif damage == "bad_hash": f.objects.data[f.binding["object_key"]] = b"changed"
    elif damage == "bad_key": f.binding["object_key"] = "incorrect"
    elif damage == "bad_media": f.binding["resource_provenance"][0]["media_type"] = "text/plain"
    elif damage == "bad_provider": f.binding["resource_provenance"][0]["provider"] = "bankone"
    elif damage == "bad_ref": f.binding["resource_provenance"][0]["opaque_ref"] = "other"
    elif damage == "bad_snapshot": f.binding["snapshot_id"] = uuid4()
    elif damage == "bad_provenance": f.binding["resource_provenance"].clear()
    elif damage == "bad_fingerprint": f.stored.source_fingerprint = "0" * 64
    elif damage == "unknown_version": f.stored.projection_version = "future"
    elif damage == "oversized": f.objects.data[f.binding["object_key"]] = b"x" * (1024 * 1024 + 1)
    with pytest.raises((ValueError, KeyError)):
        f.replay.reproject_stored_source(f.repo, f.stored.source_revision_id, object_store=f.objects)
    assert f.objects.puts == 0


def test_offline_replay_bounds_total_deadline(saved_source):
    f = saved_source
    def slow(key, *, max_bytes):
        time.sleep(.2); return f.raw
    f.objects.get_object = slow
    before = time.monotonic()
    with pytest.raises(ValueError, match="DEADLINE"):
        f.replay.reproject_stored_source(f.repo, f.stored.source_revision_id, object_store=f.objects, deadline_seconds=.03)
    assert time.monotonic() - before < .15


def test_bounded_object_read_closes_response_and_rejects_size():
    from autodata_ingestion.worker import ArticleObjectStore
    from io import BytesIO
    class Response(BytesIO):
        released = False
        def release_conn(self): self.released = True
    store = ArticleObjectStore.__new__(ArticleObjectStore); store.bucket = "fixture"
    for payload, limit, fails in [(b"abc", 3, False), (b"abcd", 3, True)]:
        response = Response(payload)
        store.client = SimpleNamespace(get_object=lambda *a: response)
        if fails:
            with pytest.raises(ValueError): store.get_object("key", max_bytes=limit)
        else: assert store.get_object("key", max_bytes=limit) == payload
        assert response.closed and response.released


# These tests run only inside the isolated lifecycle Compose stack.
from lifecycle_support import runtime, fresh_database


def seed_v1(runtime, monkeypatch, *, xml=True):
    from autodata_ingestion import source_article_capture as capture_module
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    original = capture_module.capture_source_article
    if xml:
        runtime.article_id = runtime.articles["banktwo"]
        runtime.servers["banktwo"].body(json.dumps({"_embedded": {"data": {"article": {"content": XML}}}}).encode(), "application/hal+json")
    def historical(*args, **kwargs):
        captured = original(*args, **kwargs)
        if xml:
            document = deepcopy(captured.source_document)
            document["blocks"] = [{"block_id": "historical", "type": "paragraph", "text": XML,
                                   "evidence_ids": list(captured.context.evidence_ids)}]
            captured = replace(captured, source_document=document, source_body=XML, source_steps=[])
        return replace(captured, projection_version="source-projection-v1")
    monkeypatch.setattr(capture_module, "capture_source_article", historical)
    runtime.ensure()
    run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
                           object_store=runtime.objects, model_client=None)
    monkeypatch.setattr(capture_module, "capture_source_article", original)
    runtime.reset_counters()
    return runtime.read_current()["source_revision_id"]


def all_rows(repo):
    with repo.connect() as conn:
        return {table: conn.execute("SELECT * FROM " + table).fetchall() for table in (
            "canonical_articles", "source_fetch_jobs", "canonical_article_source_revisions",
            "canonical_article_source_observations", "canonical_article_revisions", "publication_events",
            "canonical_article_rewrite_attempts", "source_snapshots", "source_artifacts")}


def test_source_only_atomic_apply_preview_idempotency_and_later_normal_owner(runtime, monkeypatch):
    from autodata_ingestion.source_revision_reprojection import reproject_stored_source, apply_source_reprojection
    from autodata_ingestion.article_lifecycle_store import load_source_revision
    old_id = seed_v1(runtime, monkeypatch)
    before = all_rows(runtime.repo)
    captured = reproject_stored_source(runtime.repo, old_id, object_store=runtime.objects)
    assert all_rows(runtime.repo) == before
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 0}
    applied = apply_source_reprojection(runtime.repo, runtime.article_id, old_id, captured,
                                        actor="fixture", reason="offline correction")
    assert applied["status"] == "applied"
    state = runtime.read_current()
    assert state["source_revision_id"] != old_id and state["content_origin"] == "source"
    assert state["canonical_revision_id"] is None and "Check belt." in state["body"]
    assert "<maintenance_schedule" in load_source_revision(runtime.repo, old_id).source_body
    assert load_source_revision(runtime.repo, state["source_revision_id"]).projection_version == "source-projection-v2"
    with runtime.repo.connect() as conn:
        job = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (state["job_id"],)).fetchone()
        assert job["status"] == "needs_review" and job["error_code"] == "SOURCE_ONLY_REPROJECTION"
        assert job["transformation_key"] is None and not job["retryable"]
        assert job["lease_owner"] is None and job["lease_expires_at"] is None
        assert job["checkpoint"]["source_only_reprojection"] is True
    after = all_rows(runtime.repo)
    repeated = apply_source_reprojection(runtime.repo, runtime.article_id, old_id, captured,
                                          actor="fixture", reason="offline correction")
    assert repeated["status"] == "already_applied" and all_rows(runtime.repo) == after
    for table, rows in before.items():
        if table not in ("canonical_articles",): assert all(row in after[table] for row in rows)
    # A normal refresh can own the v2 transformation key; source-only never reserves it.
    from autodata_ingestion.source_job_persistence import claim_source_job, fail_source_job
    from autodata_ingestion.article_lifecycle_store import store_captured_source
    runtime.refresh(); lease = claim_source_job(runtime.repo, worker_id=uuid4())
    from autodata_ingestion.article_lifecycle import _capture_context
    normal = capture_source_article(_capture_context(runtime.repo, lease), registry=runtime.registry, object_store=runtime.objects)
    assert store_captured_source(runtime.repo, lease, normal) == state["source_revision_id"]
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT transformation_key FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()["transformation_key"] is not None
    fail_source_job(runtime.repo, lease, code="FIXTURE_DONE", retryable=False)
    with pytest.raises(ValueError, match="CURRENT_SOURCE_CHANGED"):
        apply_source_reprojection(runtime.repo, runtime.article_id, old_id, captured, actor="fixture", reason="stale preview")


@pytest.mark.parametrize("point", ["job_created", "source_inserted", "pointer_updated"])
def test_source_only_failures_roll_back_entire_transaction(runtime, monkeypatch, point):
    from autodata_ingestion import source_revision_reprojection as replay
    from autodata_ingestion import article_lifecycle_store as store
    old_id = seed_v1(runtime, monkeypatch)
    captured = replay.reproject_stored_source(runtime.repo, old_id, object_store=runtime.objects)
    before = all_rows(runtime.repo)
    # Database trigger injection tests the real transaction, rather than a test hook.
    with runtime.repo.connect() as conn:
        if point == "job_created": table, timing = "source_fetch_jobs", "AFTER INSERT"
        elif point == "source_inserted": table, timing = "canonical_article_source_revisions", "AFTER INSERT"
        else: table, timing = "canonical_articles", "AFTER UPDATE OF current_source_revision_id"
        conn.execute("CREATE FUNCTION fail_reprojection() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'fixture failure'; END $$")
        conn.execute("CREATE TRIGGER fail_reprojection " + timing + " ON " + table + " FOR EACH ROW EXECUTE FUNCTION fail_reprojection()")
    import psycopg
    with pytest.raises(psycopg.Error):
        replay.apply_source_reprojection(runtime.repo, runtime.article_id, old_id, captured, actor="fixture", reason="rollback")
    assert all_rows(runtime.repo) == before


def test_source_only_queue_exclusion_exact_claim_and_pointer_race(runtime, monkeypatch):
    from autodata_ingestion import source_revision_reprojection as replay
    from autodata_ingestion.source_job_persistence import claim_source_job, claim_source_only_job, LeaseLost
    old_id = seed_v1(runtime, monkeypatch)
    captured = replay.reproject_stored_source(runtime.repo, old_id, object_store=runtime.objects)
    # A pending unrelated normal job must remain untouched by exact-ID apply.
    from autodata_ingestion.source_job_persistence import ensure_article_job
    other = runtime.articles["bankone"]
    unrelated = ensure_article_job(runtime.repo, other, normalization_version="ordered-article-v1", rewrite_profile_version="technical-prose-v1")
    with runtime.repo.connect() as conn:
        with conn.cursor() as cur, pytest.raises(LeaseLost):
            claim_source_only_job(cur, unrelated.job_id, other, worker_id=uuid4())
    replay.apply_source_reprojection(runtime.repo, runtime.article_id, old_id, captured, actor="fixture", reason="target only")
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT status FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (unrelated.job_id,)).fetchone()["status"] == "pending"
        job = runtime.current_job_id()
        conn.execute("UPDATE source_fetch_jobs SET status='pending' WHERE source_fetch_job_id=%s", (job,))
    assert claim_source_job(runtime.repo, worker_id=uuid4()).job_id == unrelated.job_id
    assert claim_source_job(runtime.repo, worker_id=uuid4()) is None
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE source_fetch_jobs SET status='processing',retry_count=max_attempts,lease_owner=%s,heartbeat_at=clock_timestamp(),lease_expires_at=clock_timestamp()-interval '1 second' WHERE source_fetch_job_id=%s", (uuid4(),job))
    assert claim_source_job(runtime.repo, worker_id=uuid4()) is None
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT status FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job,)).fetchone()["status"] == "processing"
    with pytest.raises((ValueError, KeyError)):
        replay.apply_source_reprojection(runtime.repo, runtime.article_id, uuid4(), captured, actor="fixture", reason="race")


@pytest.fixture
def reprojection_cli():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[3] / "scripts/dev/reproject_article_source.py"
    spec = importlib.util.spec_from_file_location("reproject_cli", path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def test_cli_defaults_to_preview_with_safe_output(saved_source, reprojection_cli, capsys, monkeypatch):
    f = saved_source; cli = reprojection_cli
    monkeypatch.setattr(cli, "reproject_stored_source", lambda *a, **kw: f.captured)
    cli.main(["--article-id", str(__import__('autodata_ingestion.article_lifecycle_types', fromlist=['article_id']).article_id(f.captured.context.key)),
              "--source-revision-id", str(f.stored.source_revision_id)], repo=f.repo, object_store=f.objects)
    output = capsys.readouterr().out
    assert json.loads(output)["status"] == "preview"
    assert "Check belt" not in output and "fixture:body" not in output and "provider-rev" not in output


def test_cli_apply_requires_preview_binding_and_actor_reason(saved_source, reprojection_cli, monkeypatch):
    f = saved_source; cli = reprojection_cli
    from autodata_ingestion.article_lifecycle_types import article_id
    args = ["--article-id", str(article_id(f.captured.context.key)), "--source-revision-id", str(f.stored.source_revision_id), "--apply"]
    with pytest.raises(SystemExit): cli.main(args, repo=f.repo, object_store=f.objects)
    monkeypatch.setattr(cli, "reproject_stored_source", lambda *a, **kw: f.captured)
    calls = []
    monkeypatch.setattr(cli, "apply_source_reprojection", lambda *a, **kw: calls.append(a) or {"status": "applied"})
    args += ["--actor", "fixture", "--reason", "offline", "--expected-fingerprint", "0" * 64,
             "--expected-body-sha256", f.binding["content_sha256"]]
    with pytest.raises(ValueError, match="PREVIEW_BINDING"):
        cli.main(args, repo=f.repo, object_store=f.objects)
    assert calls == []
    args[-3] = f.captured.source_fingerprint
    cli.main(args, repo=f.repo, object_store=f.objects)
    assert len(calls) == 1


def test_apply_rejects_active_normal_refresh_and_changed_preview(runtime, monkeypatch):
    from autodata_ingestion import source_revision_reprojection as replay
    old_id = seed_v1(runtime, monkeypatch)
    captured = replay.reproject_stored_source(runtime.repo, old_id, object_store=runtime.objects)
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="PREVIEW_BINDING"):
        replay.apply_source_reprojection(runtime.repo, runtime.article_id, old_id,
            replace(captured, source_fingerprint="0" * 64), actor="fixture", reason="bad preview")
    assert all_rows(runtime.repo) == before
    runtime.refresh()
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="ACTIVE_NORMAL_JOB"):
        replay.apply_source_reprojection(runtime.repo, runtime.article_id, old_id, captured,
                                        actor="fixture", reason="normal refresh active")
    assert all_rows(runtime.repo) == before


def test_offline_deadline_includes_repository_reads(saved_source, monkeypatch):
    f = saved_source
    def slow_load(*args):
        time.sleep(.2); return f.stored
    monkeypatch.setattr(f.replay, "load_source_revision", slow_load)
    started = time.monotonic()
    with pytest.raises(ValueError, match="DEADLINE"):
        f.replay.reproject_stored_source(f.repo, f.stored.source_revision_id, object_store=f.objects,
                                         deadline_seconds=.03)
    assert time.monotonic() - started < .15


def test_replay_retains_legacy_blob_id_without_rewriting_evidence_identity(saved_source):
    f = saved_source
    deterministic_id = str(f.stored.body_source_snapshot_id)
    saved_id = uuid4()
    f.stored.body_source_snapshot_id = saved_id
    f.stored.context = replace(f.stored.context, evidence_ids=(deterministic_id,))
    f.stored.evidence_manifest = [{"evidence_id": deterministic_id, "body_source_snapshot_id": str(saved_id)}]
    f.binding["snapshot_id"] = saved_id
    f.binding["resource_provenance"][0]["source_snapshot_id"] = str(saved_id)
    captured = f.replay.reproject_stored_source(f.repo, f.stored.source_revision_id, object_store=f.objects)
    assert captured.body_source_snapshot_id == saved_id
    assert captured.evidence_manifest == f.stored.evidence_manifest
    assert captured.context.evidence_ids == (deterministic_id,)


def test_repeat_apply_of_v2_current_source_is_idempotent(runtime, monkeypatch):
    from autodata_ingestion import source_revision_reprojection as replay
    old_id = seed_v1(runtime, monkeypatch)
    captured = replay.reproject_stored_source(runtime.repo, old_id, object_store=runtime.objects)
    replay.apply_source_reprojection(runtime.repo, runtime.article_id, old_id, captured,
                                     actor="fixture", reason="v1 correction")
    current_id = runtime.read_current()["source_revision_id"]
    v2 = replay.reproject_stored_source(runtime.repo, current_id, object_store=runtime.objects)
    first = replay.apply_source_reprojection(runtime.repo, runtime.article_id, current_id, v2,
                                              actor="fixture", reason="v2 replay")
    before = all_rows(runtime.repo)
    second = replay.apply_source_reprojection(runtime.repo, runtime.article_id, current_id, v2,
                                               actor="fixture", reason="v2 replay")
    assert first["source_revision_id"] == second["source_revision_id"] == str(current_id)
    assert second["status"] == "already_applied" and all_rows(runtime.repo) == before


def seed_historical_figure(runtime, monkeypatch, provider, *, version="source-projection-v2",
                           publish=False, body_fixture=None):
    from io import BytesIO
    from PIL import Image
    from autodata_ingestion import source_article_capture as capture_module
    from autodata_ingestion.article_lifecycle import run_article_worker_once

    runtime.article_id = runtime.articles[provider]
    server = runtime.servers[provider]
    body, media = body_fixture or (
        b'<p>Remove the pump.</p><img data-resource-ref="figure" alt="Pump alignment">'
        b'<p>Install the replacement.</p>', "text/html",
    )
    server.body(body, media, assets=["figure"])
    figure = BytesIO()
    Image.new("RGB", (24, 24), "green").save(figure, format="PNG")
    server.body(figure.getvalue(), "image/png", ref="figure", kind="asset")
    original = capture_module.capture_source_article

    def historical(*args, **kwargs):
        captured = original(*args, **kwargs)
        document = deepcopy(captured.source_document)
        blocks = document["blocks"]
        first, image, last = blocks
        assert image["type"] == "image"
        blocks[:] = [first, last, image]
        prefix = first["block_id"].rsplit(":", 1)[0]
        for order, block in enumerate(blocks, 1):
            block.update(source_order=order, block_id=f"{prefix}:{order:04d}")
        body, steps, images = capture_module.project_document(document)
        return replace(captured, source_document=document, source_body=body, source_steps=steps,
                       source_images=images, projection_version=version)

    model = runtime.terra_client() if publish else None
    with monkeypatch.context() as legacy:
        legacy.setattr(capture_module, "capture_source_article", historical)
        runtime.ensure()
        assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
                                       object_store=runtime.objects, model_client=model)
    state = runtime.read_current()
    assert bool(state["canonical_revision_id"]) == publish
    assert state["document"]["blocks"][-1]["type"] == "image"
    runtime.reset_counters()
    return state["source_revision_id"]


def media_preview_args(runtime, old_id):
    from autodata_ingestion.source_media_replay import media_replay_document_hash, preview_media_replay
    binding, captured = preview_media_replay(runtime.repo, old_id, object_store=runtime.objects)
    return {
        "object_store": runtime.objects,
        "expected_observation_id": binding.source_observation_id,
        "expected_fingerprint": binding.source_fingerprint,
        "expected_body_sha256": binding.body_sha256,
        "expected_document_sha256": media_replay_document_hash(captured),
        "actor": "fixture",
        "reason": "restore figure before installation",
    }


def _store_legacy_positioned_figure_source(runtime, monkeypatch, prose, profile, model=None):
    from io import BytesIO
    from PIL import Image
    from autodata_ingestion import source_article_capture as capture_module
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.article_lifecycle_types import NORMALIZATION_VERSION
    from autodata_ingestion.source_job_persistence import ensure_article_job
    from test_first_draft_recovery_worker import scope_fixture_article
    from test_positioned_figure_labels import FRAME

    scope_fixture_article(runtime)
    with runtime.repo.connect() as conn:
        banktwo = conn.execute("""
            SELECT b.canonical_article_id FROM canonical_articles a
            JOIN canonical_articles b USING(vehicle_configuration_id)
            WHERE a.canonical_article_id=%s AND b.provider_slug='banktwo'
            """, (runtime.article_id,)).fetchone()["canonical_article_id"]
        conn.execute("UPDATE canonical_articles SET target_rewrite_profile_version=%s WHERE canonical_article_id=%s",
                     (profile, banktwo))
    runtime.articles["banktwo"] = runtime.article_id = banktwo
    server = runtime.servers["banktwo"]
    markup = prose.replace("{figure}", FRAME.replace('src="/fixture.png"', 'data-resource-ref="figure"'))
    server.body(markup.encode(), "text/html", assets=["figure"])
    image = BytesIO()
    Image.new("RGB", (24, 12), "green").save(image, format="PNG")
    server.body(image.getvalue(), "image/png", ref="figure", kind="asset")
    capture = capture_module.capture_source_article
    with monkeypatch.context() as old:
        old.setattr(capture_module, "capture_source_article", lambda *args, **kwargs: capture(
            *args, **{**kwargs, "keep_positioned_figure_labels": False},
        ))
        ensure_article_job(runtime.repo, banktwo, normalization_version=NORMALIZATION_VERSION,
                           rewrite_profile_version=profile)
        assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
                                       object_store=runtime.objects, model_client=model)
    return banktwo, runtime.read_current()


def _positioned_figure_reprojection(runtime, old_id):
    from autodata_ingestion.article_lifecycle_types import digest_json
    from autodata_ingestion.positioned_figure_replay import preview_positioned_figure_replay

    binding, projected = preview_positioned_figure_replay(runtime.repo, old_id, object_store=runtime.objects)
    return projected, dict(
        object_store=runtime.objects, positioned_labels=True, expected_observation_id=binding.source_observation_id,
        expected_fingerprint=binding.source_fingerprint, expected_body_sha256=binding.body_sha256,
        expected_document_sha256=digest_json(projected.source_document), actor="fixture", reason="restore labels",
    )


def test_positioned_figure_reprojection_keeps_the_source_readable_and_is_idempotent(runtime, monkeypatch):
    from autodata_ingestion.source_revision_reprojection import apply_media_reprojection

    banktwo, source = _store_legacy_positioned_figure_source(
        runtime, monkeypatch, "<p>Inspect the fixture.</p>{figure}", "technical-prose-v1",
    )
    old_id = source["source_revision_id"]
    assert source["content_origin"] == "source" and source["canonical_revision_id"] is None
    projected, arguments = _positioned_figure_reprojection(runtime, old_id)
    runtime.reset_counters()
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match="PREVIEW_BINDING_MISMATCH"):
        apply_media_reprojection(runtime.repo, banktwo, old_id, **{**arguments, "expected_document_sha256": "0" * 64})
    assert all_rows(runtime.repo) == before
    result = apply_media_reprojection(runtime.repo, banktwo, old_id, **arguments)
    current = runtime.read_current()
    assert current["content_origin"] == "source" and current["availability"] == "available"
    assert str(current["source_revision_id"]) == result["source_revision_id"] != str(old_id)
    assert current["document"] == projected.source_document
    assert current["images"] == projected.source_images
    image_digests = lambda state: [(image["storage_key"], image["content_sha256"]) for image in state["images"]]
    assert image_digests(current) == image_digests(source)
    after = all_rows(runtime.repo)
    assert apply_media_reprojection(runtime.repo, banktwo, old_id, **arguments) == {**result, "status": "already_applied"}
    assert all_rows(runtime.repo) == after
    for table in ("source_snapshots", "source_artifacts", "canonical_article_revisions", "publication_events"):
        assert before[table] == after[table]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 1}


@pytest.mark.parametrize("requires_direction_repair", [False, True])
def test_archived_rewrite_publishes_against_the_reprojected_figure_source(runtime, monkeypatch, requires_direction_repair):
    from uuid import UUID

    from autodata_ingestion.article_lifecycle_store import automatic_candidate_validation
    from autodata_ingestion.article_lifecycle_types import AUTOMATIC_REWRITE_PROFILE
    from autodata_ingestion.positioned_figure_draft import METHOD, recover_positioned_figure_draft
    from autodata_ingestion.workshop_quality import QualityHold, WORDING_LOW
    from autodata_ingestion.source_job_persistence import load_projected_first_draft, publish_source_bound_first_draft
    from autodata_ingestion.source_revision_reprojection import apply_media_reprojection
    from test_source_bound_correction_worker import attempt_rows

    if requires_direction_repair:
        instruction = "Install the inlet tube, and install the front access shield; refer to the appropriate Example Service Manual."
        rewrite = "Put the inlet tube and front access shield in place, consulting the appropriate Example Service Manual."
    else:
        instruction = "Install the shield."
        rewrite = "Fit the shield."
    measurement = "Tube length: 18 mm."
    description = "The protective cover prevents dirt from entering the connector."

    class Model:
        _model = "fixture"

        def complete_json(self, prompt):
            edits = {
                instruction: rewrite,
                description: "Dirt stays out of the connector because the cover blocks it.",
            }
            return {"introduction": "The tube has a length of 18 mm.", "replacements": [
                {"block_id": slot["block_id"], "path": slot["path"], "text": edits.get(slot["text"], slot["text"]),
                 "action": slot["required_action"], "reason": "Preserve the exact measurement." if slot["text"] == measurement else ""}
                for slot in json.loads(prompt)["slots"]
            ]}

    banktwo, source = _store_legacy_positioned_figure_source(
        runtime, monkeypatch,
        f"<p>{description}</p>{{figure}}<ol><li>{instruction}</li></ol><p>{measurement}</p>",
        AUTOMATIC_REWRITE_PROFILE, model=Model(),
    )
    assert source["content_origin"] == "source" and source["processing_error_code"] == "REWRITE_UNCHANGED"
    old_job, old_source = source["job_id"], source["source_revision_id"]
    [archived] = attempt_rows(runtime, old_job)
    assert archived["status"] == "failed"
    projected, reprojection = _positioned_figure_reprojection(runtime, old_source)
    current = apply_media_reprojection(runtime.repo, banktwo, old_source, **reprojection)
    source_only = runtime.read_current()
    assert source_only["content_origin"] == "source" and source_only["document"] == projected.source_document
    with runtime.repo.connect() as conn, conn.cursor() as cursor:
        job = cursor.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                             (UUID(current["job_id"]),)).fetchone()
        document, previous, attempt, _ = load_projected_first_draft(cursor, job, old_job)
    candidate = recover_positioned_figure_draft(previous, document, attempt)
    assert candidate.evidence["removed_label_slots"] == 3
    assert candidate.evidence["introduction_replaced"]
    if requires_direction_repair:
        assert len(candidate.evidence["corrected_paths"]) == 1
        assert "The front access shield must also be installed." in candidate.response["replacements"][1]["text"]
    else:
        assert candidate.evidence["corrected_paths"] == []
    arguments = dict(
        expected_job_id=current["job_id"], expected_source_revision_id=current["source_revision_id"],
        recovery_method=METHOD, expected_recovery_hash=candidate.evidence["output_hash"],
        projected_from_job_id=old_job, actor="fixture", reason="Restore archived prose for the repositioned diagrams.",
    )
    runtime.reset_counters()
    before = all_rows(runtime.repo)
    for override in ({"projected_from_job_id": uuid4()}, {"expected_recovery_hash": "0" * 64}):
        with pytest.raises(ValueError, match="FIRST_DRAFT_ARCHIVE_RECOVERY_MISMATCH"):
            publish_source_bound_first_draft(runtime.repo, banktwo, **{**arguments, **override})
    assert all_rows(runtime.repo) == before

    if requires_direction_repair:
        # The repaired compound instruction still repeats too much of the source.
        with pytest.raises(QualityHold, match=WORDING_LOW):
            publish_source_bound_first_draft(runtime.repo, banktwo, **arguments)
        assert all_rows(runtime.repo) == before
        assert runtime.read_current() == source_only
        return

    def interrupt(phase):
        assert phase == "inside_publication"
        raise RuntimeError("fixture publication interrupted")

    with pytest.raises(RuntimeError, match="fixture publication interrupted"):
        publish_source_bound_first_draft(runtime.repo, banktwo, **arguments, hooks=interrupt)
    assert all_rows(runtime.repo) == before
    assert runtime.read_current() == source_only

    result = publish_source_bound_first_draft(runtime.repo, banktwo, **arguments)
    after = all_rows(runtime.repo)
    replay = publish_source_bound_first_draft(runtime.repo, banktwo, **arguments)
    assert result.created and not replay.created and replay.published_revision_id == result.published_revision_id
    assert all_rows(runtime.repo) == after
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 1}
    assert attempt_rows(runtime, old_job) == [archived] and attempt_rows(runtime, result.job_id) == []
    canonical = runtime.read_current()
    assert canonical["content_origin"] == "canonical" and str(canonical["source_revision_id"]) == current["source_revision_id"]
    assert rewrite in canonical["body"]
    layouts = lambda state: [block["figure_layout"] for block in state["document"]["blocks"] if block.get("figure_layout")]
    assert layouts(canonical) == layouts(source_only) and layouts(source_only)
    with runtime.repo.connect() as conn, conn.cursor() as cursor:
        published = cursor.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s",
                                   (result.published_revision_id,)).fetchone()
        job = cursor.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (result.job_id,)).fetchone()
        assert automatic_candidate_validation(cursor, job, published, require_current=True).report == published["validation_report"]


@pytest.mark.parametrize(("provider", "version"), [("bankone", "source-projection-v1"),
                                                ("banktwo", "source-projection-v2")])
def test_retained_figure_apply_and_next_refresh(runtime, monkeypatch, reprojection_cli, capsys, provider, version):
    import psycopg
    from autodata_ingestion.article_lifecycle import _capture_context
    from autodata_ingestion.article_lifecycle_store import load_source_revision, store_captured_source
    from autodata_ingestion.article_lifecycle_types import transformation_key
    from autodata_ingestion.source_job_persistence import claim_source_job

    old_id = seed_historical_figure(runtime, monkeypatch, provider, version=version)
    before = all_rows(runtime.repo)
    argv = ["--article-id", str(runtime.article_id), "--source-revision-id", str(old_id), "--retained-media"]
    cli = lambda args: reprojection_cli.main(args, repo=runtime.repo, object_store=runtime.objects)
    assert cli(argv) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "preview" and preview["image_count"] == 1
    assert all_rows(runtime.repo) == before
    apply = [*argv, "--apply", "--actor", "fixture", "--reason", "restore position",
             "--expected-fingerprint", preview["source_fingerprint"], "--expected-body-sha256", preview["body_sha256"],
             "--expected-observation-id", preview["source_observation_id"],
             "--expected-document-sha256", preview["document_sha256"]]
    with pytest.raises(ValueError, match="PREVIEW_BINDING"):
        cli([*apply[:-1], "0" * 64])
    with pytest.raises(SystemExit):
        cli(apply[:-2])
    capsys.readouterr()
    assert all_rows(runtime.repo) == before
    assert cli(apply) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "applied"
    current = runtime.read_current()
    new_id = current["source_revision_id"]
    assert str(new_id) == result["source_revision_id"]
    assert current["processing_state"] == "needs_review" and current["content_origin"] == "source"
    assert current["canonical_revision_id"] is None
    assert [block["type"] for block in current["document"]["blocks"]] == ["paragraph", "image", "paragraph"]
    assert current["document"]["blocks"][1]["alt"] == "Pump alignment"
    original = load_source_revision(runtime.repo, old_id)
    fixed = load_source_revision(runtime.repo, new_id)
    assert fixed.projection_version == "source-projection-v3"
    for name in ("source_fingerprint", "body_source_snapshot_id", "resource_manifest", "evidence_manifest", "source_body"):
        assert getattr(original, name) == getattr(fixed, name)

    after = all_rows(runtime.repo)
    assert cli(apply) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_applied"
    assert all_rows(runtime.repo) == after
    for table in ("source_snapshots", "source_artifacts", "canonical_article_revisions", "publication_events"):
        assert before[table] == after[table]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 1}
    with pytest.raises(psycopg.errors.CheckViolation, match="projection downgrade"), runtime.repo.connect() as conn:
        conn.execute("UPDATE canonical_articles SET current_source_revision_id=%s WHERE canonical_article_id=%s",
                     (old_id, runtime.article_id))

    runtime.refresh()
    lease = claim_source_job(runtime.repo, worker_id=uuid4())
    normal = capture_source_article(_capture_context(runtime.repo, lease), registry=runtime.registry, object_store=runtime.objects)
    assert normal.projection_version == "source-projection-v2"
    assert store_captured_source(runtime.repo, lease, normal) == new_id
    with runtime.repo.connect() as conn:
        job = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()
    assert job["transformation_key"] == transformation_key(
        runtime.article_id, normal.source_fingerprint, lease.normalization_version, lease.rewrite_profile_version,
        projection_version="source-projection-v3",
    )


@pytest.mark.parametrize("blocker", ["active_job", "withdrawn_asset", "published"])
def test_retained_figure_apply_fences_writes(runtime, monkeypatch, blocker):
    from autodata_ingestion.source_revision_reprojection import apply_media_reprojection

    old_id = seed_historical_figure(runtime, monkeypatch, "bankone", publish=blocker == "published")
    args = media_preview_args(runtime, old_id)
    if blocker == "active_job":
        runtime.refresh()
        expected = "ACTIVE_NORMAL_JOB"
    elif blocker == "withdrawn_asset":
        with runtime.repo.connect() as conn:
            conn.execute("""UPDATE source_snapshots SET takedown_status='takedown'
                WHERE content_sha256=(SELECT resource_manifest->1->>'sha256'
                FROM canonical_article_source_revisions WHERE source_revision_id=%s)""", (old_id,))
        expected = "WITHDRAWN"
    else:
        expected = "PUBLISHED_REVISION"
    before = all_rows(runtime.repo)
    with pytest.raises(ValueError, match=expected):
        apply_media_reprojection(runtime.repo, runtime.article_id, old_id, **args)
    assert all_rows(runtime.repo) == before


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("numbered", [False, True], ids=["nested", "authored-ordinals"])
def test_list_capture_uses_new_projection_without_replacing_published_prose(runtime, monkeypatch, published, numbered):
    from autodata_ingestion import source_article_capture as capture_module
    from autodata_ingestion.article_lifecycle import _capture_context, run_article_worker_once
    from autodata_ingestion.article_lifecycle_store import load_source_revision, store_captured_source
    from autodata_ingestion.source_job_persistence import claim_source_job

    warning = {"type": "callout", "label": "Warning", "text": "Do not run the pump dry."}
    first_item = {"text": "Remove the pump.", "blocks": [warning]}
    procedure = {"type": "ordered_list", "items": [first_item]}
    if numbered:
        procedure["start"] = 4
        procedure["items"].extend([
            {"text": "Discard the seal.", "number": 9},
            "Install the pump.",
        ])
    runtime.servers[runtime.provider].body(json.dumps({"blocks": [procedure]}).encode(), "application/json")

    build_capture = capture_module.capture_source_article

    def flattened(*args, **kwargs):
        captured = build_capture(*args, **kwargs)
        document = deepcopy(captured.source_document)
        document["blocks"][0].pop("start", None)
        document["blocks"][0]["items"] = ["Remove the pump."]
        if numbered:
            document["blocks"][0]["items"].extend(["Discard the seal.", "Install the pump."])
        body, steps, images = capture_module.project_document(document)
        return replace(captured, source_document=document, source_body=body, source_steps=steps, source_images=images)

    with monkeypatch.context() as legacy:
        legacy.setattr(capture_module, "capture_source_article", flattened)
        runtime.ensure()
        run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry, object_store=runtime.objects,
                                model_client=runtime.terra_client() if published else None)
    old = runtime.read_current()
    assert (old["canonical_revision_id"] is not None) == published
    revision = load_source_revision(runtime.repo, old["source_revision_id"])
    assert revision.projection_version == "source-projection-v2"
    assert "Do not run" not in revision.source_body

    runtime.refresh()
    lease = claim_source_job(runtime.repo, worker_id=uuid4())
    updated = build_capture(_capture_context(runtime.repo, lease), registry=runtime.registry, object_store=runtime.objects)
    assert updated.source_fingerprint == revision.source_fingerprint
    selected = store_captured_source(runtime.repo, lease, updated)
    state = runtime.read_current()
    if published:
        assert selected == revision.source_revision_id
        assert state["canonical_revision_id"] == old["canonical_revision_id"]
    else:
        assert selected != revision.source_revision_id and state["source_revision_id"] == selected
        fixed = load_source_revision(runtime.repo, selected)
        expected = "source-projection-v4" if numbered else "source-projection-v3"
        assert fixed.projection_version == expected
        fixed_list = fixed.source_document["blocks"][0]
        assert fixed_list["items"][0]["blocks"][0]["text"] == "Do not run the pump dry."
        if numbered:
            assert fixed_list["start"] == 4
            assert fixed_list["items"][1]["number"] == 9
            assert [step["number"] for step in fixed.source_steps] == [4, 9, 10]


@pytest.mark.parametrize("published", [False, True])
def test_apply_authored_heading_projection_preserves_existing_publication(runtime, monkeypatch, published):
    from autodata_ingestion import source_article_capture as capture
    from autodata_ingestion.article_lifecycle import _capture_context, run_article_worker_once
    from autodata_ingestion.article_lifecycle_store import load_source_revision, store_captured_source
    from autodata_ingestion.source_job_persistence import claim_source_job

    runtime.servers[runtime.provider].body(
        b"<h2>Remove the cover</h2><p>Remove the pump.</p><h3>Install the pump</h3>", "text/html",
    )
    capture_current = capture.capture_source_article

    def historical(*args, **kwargs):
        return capture_current(*args, **{**kwargs, "keep_html_headings": False})

    with monkeypatch.context() as legacy:
        legacy.setattr(capture, "capture_source_article", historical)
        runtime.ensure()
        run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry, object_store=runtime.objects,
                                model_client=runtime.terra_client() if published else None)
    old = runtime.read_current()
    assert (old["canonical_revision_id"] is not None) == published
    before = load_source_revision(runtime.repo, old["source_revision_id"])
    assert before.projection_version == "source-projection-v2"

    runtime.refresh()
    lease = claim_source_job(runtime.repo, worker_id=uuid4())
    captured = capture_current(_capture_context(runtime.repo, lease), registry=runtime.registry,
                               object_store=runtime.objects, keep_html_headings=True)
    assert captured.projection_version == "source-projection-v5"
    assert captured.source_fingerprint == before.source_fingerprint
    selected = store_captured_source(runtime.repo, lease, captured)
    state = runtime.read_current()
    if published:
        assert selected == before.source_revision_id
        assert state["canonical_revision_id"] == old["canonical_revision_id"]
    else:
        revision = load_source_revision(runtime.repo, selected)
        assert revision.projection_version == "source-projection-v5"
        assert [block["type"] for block in revision.source_document["blocks"]] == ["heading", "paragraph", "heading"]
