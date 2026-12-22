"""Required acceptance uses real worker processes and isolated fixture services."""
from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from uuid import uuid4
import asyncio
import pytest
from lifecycle_support import runtime,Repository,fresh_database


def ensure_child(args):
    from autodata_ingestion.source_job_persistence import ensure_article_job
    repo,article=args
    return ensure_article_job(repo,article,normalization_version="ordered-article-v1",rewrite_profile_version="technical-prose-v1")


def test_twenty_ensures_two_processes_one_source_model_revision_event(runtime):
    with ProcessPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(ensure_child,[(runtime.repo,runtime.article_id)]*20))
    assert len({r.job_id for r in results})==1
    runtime.start_workers(2);runtime.await_publication();runtime.stop_workers()
    assert runtime.counters()=={"source":1,"asset":0,"model":1,"schedule":1}
    with runtime.repo.connect() as conn:
        for table in ("canonical_article_source_revisions","canonical_article_revisions","publication_events"):
            assert conn.execute("SELECT count(*) AS n FROM "+table).fetchone()["n"]==1


def test_queued_article_wakes_idle_worker(runtime):
    from time import monotonic, sleep

    runtime.ensure()
    runtime.start_workers(1, poll_seconds=8)
    runtime.await_publication()
    # Let the worker settle after publication before scheduling the other article.
    # The worker's eight-second fallback poll should not be needed.
    sleep(0.25)
    runtime.article_id = runtime.articles["banktwo"]
    started = monotonic()
    runtime.ensure()
    deadline = started + 3
    while monotonic() < deadline:
        if runtime.read_current()["source_revision_id"] is not None:
            break
        sleep(0.02)
    else:
        pytest.fail("second source was not retained ahead of the idle poll")
    print(f"source_job_wake_ms={round((monotonic() - started) * 1000)}")
    runtime.await_publication()
    assert runtime.counters() == {"source": 2, "asset": 0, "model": 2, "schedule": 2}


def test_warm_restart_is_provider_and_model_free(runtime):
    first=runtime.ingest_to_publication("bankone")
    runtime.restart_workers();runtime.reset_counters()
    for _ in range(100):
        assert runtime.read_current()["canonical_revision_id"]==first
        assert runtime.ensure().job_id==runtime.current_job_id()
    assert runtime.counters()=={"source":0,"asset":0,"model":0,"schedule":0}


@pytest.mark.parametrize("provider",["bankone","banktwo"])
def test_provider_bound_real_s3_capture_and_publication(runtime,provider):
    revision=runtime.ingest_to_publication(provider)
    assert runtime.read_current()["review_status"]=="UNREVIEWED"
    assert runtime.servers["banktwo" if provider=="bankone" else "bankone"].calls==[]
    with runtime.repo.connect() as conn:
        key=conn.execute("SELECT snap.object_key FROM canonical_article_source_revisions s JOIN source_snapshots snap ON snap.source_snapshot_id=s.body_source_snapshot_id WHERE s.canonical_article_id=%s",(runtime.article_id,)).fetchone()["object_key"]
    response=runtime.objects.client.get_object(runtime.bucket,key)
    try:assert response.read()==b"<ol><li>Remove the pump.</li></ol>"
    finally:response.close();response.release_conn()


def test_svg_original_and_png_derivative_survive_pg_s3_current_projection(runtime):
    """Real isolated PG/S3, normal capture/store, synthetic provider bytes only."""
    from hashlib import sha256
    from io import BytesIO
    import base64
    import json
    from PIL import Image
    from autodata_ingestion.article_lifecycle_store import store_captured_source
    from autodata_ingestion.source_job_persistence import claim_source_job

    raster = BytesIO()
    Image.new("RGB", (40, 20), "red").save(raster, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(raster.getvalue()).decode()
    original = ('<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" '
                '"http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">'
                '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20">'
                '<image width="40" height="20" href="' + uri + '"/></svg>').encode()
    runtime.servers["bankone"].body(
        b'<p>Remove the pump.</p><img data-resource-ref="svg-figure">',
        assets=["svg-figure"],
    )
    runtime.servers["bankone"].body(original, "image/svg+xml", ref="svg-figure", kind="asset")
    runtime.ensure()
    lease = claim_source_job(runtime.repo, worker_id=uuid4())
    assert lease.canonical_article_id == runtime.article_id
    captured = projection_capture(runtime, lease)
    revision = store_captured_source(runtime.repo, lease, captured)
    current = runtime.read_current()
    assert current["source_revision_id"] == revision
    assert current["availability"] == "available"
    assert current["content_origin"] == "source"
    with runtime.repo.connect() as conn:
        stored = conn.execute("SELECT resource_manifest FROM canonical_article_source_revisions WHERE source_revision_id=%s", (revision,)).fetchone()
        observation = conn.execute("SELECT resource_provenance FROM canonical_article_source_observations WHERE source_revision_id=%s", (revision,)).fetchone()
        manifest = stored["resource_manifest"]
        source = next(r for r in observation["resource_provenance"] if r["role"] == "asset_original")
        derived = next(r for r in observation["resource_provenance"] if r["role"] == "asset")
        snapshots = conn.execute("SELECT content_sha256,object_key FROM source_snapshots WHERE content_sha256 IN (%s,%s)", (source["sha256"], derived["sha256"])).fetchall()
    assert source["sha256"] == sha256(original).hexdigest()
    assert derived["derived_from_sha256"] == source["sha256"]
    assert next(r for r in manifest if r["role"] == "asset")["derived_from_sha256"] == source["sha256"]
    assert "2.9.1" in derived["derivation_version"]
    assert {r["object_key"] for r in snapshots} == {source["object_key"], derived["object_key"]}
    image = current["images"][0]
    assert image["status"] == "available" and image["media_type"] == "image/png"
    assert image["storage_key"] == derived["object_key"]
    public_projection = json.dumps({"images": current["images"], "document": current["document"]})
    assert source["object_key"] not in public_projection
    assert "image/svg+xml" not in public_projection and "<svg" not in public_projection

    def read_object(key):
        response = runtime.objects.client.get_object(runtime.bucket, key)
        try:
            return response.read()
        finally:
            response.close(); response.release_conn()

    assert read_object(source["object_key"]) == original
    assert runtime.objects.client.stat_object(runtime.bucket, image["storage_key"]).content_type == "image/png"
    with Image.open(BytesIO(read_object(image["storage_key"]))) as decoded:
        assert decoded.format == "PNG" and decoded.size == (40, 20)
        assert decoded.convert("RGB").getpixel((10, 10)) == (255, 0, 0)


@pytest.mark.parametrize("point,expected_calls",[("before_source_commit",2),("after_source_commit",1),("after_model_dispatch",1),("after_model_result_commit",1),("before_publication",1),("inside_publication",1)])
def test_process_death_resumes_durable_stage(runtime,point,expected_calls):
    runtime.ensure();runtime.pause(point);runtime.start_workers(1);runtime.await_barrier()
    job=runtime.current_job_id();runtime.kill_worker();runtime.expire_lease(job)
    runtime.barrier=None;runtime.start_workers(2);runtime.await_publication();runtime.stop_workers()
    assert runtime.counters()["source"]==(2 if point=="before_source_commit" else 1)
    assert runtime.counters()["model"]==1
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]==1
        attempts=conn.execute("SELECT status FROM canonical_article_rewrite_attempts ORDER BY created_at").fetchall()
        assert [a["status"] for a in attempts]==(["ambiguous","succeeded"] if point=="after_model_dispatch" else ["succeeded"])


def test_changed_source_keeps_identity_and_old_revision_immutable(runtime):
    old=runtime.ingest_to_publication("banktwo");runtime.stop_workers()
    with runtime.repo.connect() as conn:original=conn.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s",(old,)).fetchone()
    runtime.change_fixture_body(b"<ol><li>Remove the cover.</li></ol>")
    runtime.refresh();runtime.pause("after_source_commit");runtime.start_workers(1);runtime.await_barrier()
    assert runtime.read_current()["content_origin"]=="source"
    assert runtime.read_current()["canonical_revision_id"] is None
    runtime.release("after_source_commit");new=runtime.await_publication()
    assert new!=old
    with runtime.repo.connect() as conn:assert conn.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s",(old,)).fetchone()==original


def test_revision_only_refresh_reuses_publication_with_new_observation(runtime):
    old=runtime.ingest_to_publication("bankone");runtime.stop_workers();runtime.reset_counters()
    runtime.servers["bankone"].source_revision="revision-2"
    runtime.refresh();runtime.start_workers(2)
    runtime.wait_for(lambda:runtime.read_current()["processing_state"]=="completed")
    assert runtime.read_current()["canonical_revision_id"]==old
    assert runtime.read_current()["source_version"]=="revision-2"
    assert runtime.counters()=={"source":1,"asset":0,"model":0,"schedule":1}
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_source_observations").fetchone()["n"]==2
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]==1


@pytest.mark.parametrize("mode,code",[("unchanged","REWRITE_UNCHANGED"),("unsafe","REWRITE_PROTECTED_MUTATION")])
def test_invalid_or_unchanged_model_retains_readable_source(runtime,mode,code):
    runtime.model.mode=mode;runtime.ensure();runtime.start_workers(2);runtime.await_phase("needs_review")
    state=runtime.read_current()
    assert state["content_origin"]=="source" and state["processing_error_code"]==code
    assert "Remove the pump." in state["body"]
    with runtime.repo.connect() as conn:assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]==0


def test_unchanged_refresh_reuses_exhausted_transform_without_reset(runtime):
    runtime.model.mode="transport";runtime.ensure();runtime.start_workers(2)
    for claim in range(1,4):
        def reached_attempt():
            with runtime.repo.connect() as conn:
                row=conn.execute("SELECT retry_count,status FROM source_fetch_jobs WHERE source_fetch_job_id=%s",(runtime.current_job_id(),)).fetchone()
            return row["retry_count"]==claim and row["status"] in {"failed","dead_letter"}
        runtime.wait_for(reached_attempt)
        if claim<3:
            with runtime.repo.connect() as conn:assert conn.execute("SELECT retry_count FROM source_fetch_jobs WHERE source_fetch_job_id=%s",(runtime.current_job_id(),)).fetchone()["retry_count"]==claim
            runtime.make_due()
    runtime.stop_workers()
    with runtime.repo.connect() as conn:owner=conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",(runtime.current_job_id(),)).fetchone()
    assert owner["status"]=="dead_letter" and owner["retry_count"]==3
    runtime.reset_counters();runtime.refresh();runtime.start_workers(2)
    runtime.wait_for(lambda:runtime.read_current()["job_id"]==owner["source_fetch_job_id"])
    runtime.stop_workers()
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",(owner["source_fetch_job_id"],)).fetchone()==owner
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_source_observations").fetchone()["n"]==2
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_revisions").fetchone()["n"]==0
    assert runtime.counters()=={"source":1,"asset":0,"model":0,"schedule":1}
    runtime.reset_counters()
    for _ in range(100):assert runtime.ensure().job_id==owner["source_fetch_job_id"]
    assert runtime.counters()=={"source":0,"asset":0,"model":0,"schedule":0}


def test_real_nats_ack_before_mark_replay_is_one_logical_event_and_fenced(runtime,monkeypatch):
    import json
    import nats
    from autodata_enrichment import outbox
    runtime.ingest_to_publication("bankone");runtime.stop_workers()
    for name,value in runtime.env.items():monkeypatch.setenv(name,value)
    first=outbox._claim_next_event(3)
    assert first is not None
    async def send_twice():
        connection=await nats.connect("nats://nats:4222",connect_timeout=1)
        try:
            js=connection.jetstream();await outbox._ensure_stream(js)
            subscription=await js.pull_subscribe("catalog.article.published",durable="fixture-"+uuid4().hex,stream="AUTODATA_CATALOG")
            ack=await outbox.publish_event(first,js)
            with runtime.repo.connect() as conn:
                conn.execute("UPDATE publication_events SET delivery_lease_expires_at=clock_timestamp()-interval '1 second' WHERE publication_event_id=%s",(first.publication_event_id,))
            second=outbox._claim_next_event(3)
            assert second.publication_event_id==first.publication_event_id and second.delivery_lease_token==first.delivery_lease_token+1
            replay=await outbox.publish_event(second,js)
            assert replay.seq==ack.seq and replay.duplicate
            with pytest.raises(outbox.DeliveryLeaseLost):outbox._mark_delivered(first)
            outbox._mark_delivered(second)
            # Consumers independently deduplicate the immutable logical key.
            with runtime.repo.connect() as conn:conn.execute("CREATE TABLE fixture_event_keys (idempotency_key text PRIMARY KEY)")
            received=[]
            deadline=__import__('time').monotonic()+10
            while __import__('time').monotonic()<deadline:
                messages=await subscription.fetch(1,timeout=1)
                message=messages[0];value=json.loads(message.data)
                await message.ack()
                if value["event_id"]!=first.publication_event_id:continue
                for _ in range(2):
                    with runtime.repo.connect() as conn:conn.execute("INSERT INTO fixture_event_keys VALUES (%s) ON CONFLICT DO NOTHING",(value["idempotency_key"],))
                received.append(value);break
            assert len(received)==1
            await js.delete_consumer("AUTODATA_CATALOG",subscription._consumer)
        finally:await connection.close()
    asyncio.run(send_twice())
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM fixture_event_keys").fetchone()["n"]==1
        row=conn.execute("SELECT delivery_status,delivery_attempts FROM publication_events").fetchone()
        assert row=={"delivery_status":"published","delivery_attempts":2}


def test_broker_outage_keeps_canonical_publication_and_pending_event(runtime,monkeypatch):
    from autodata_enrichment.outbox import relay_pending_events
    revision=runtime.ingest_to_publication("banktwo");runtime.stop_workers()
    for name,value in runtime.env.items():monkeypatch.setenv(name,value)
    result=asyncio.run(relay_pending_events(nats_url="nats://127.0.0.1:1"))
    assert result["claimed"]==0
    assert runtime.read_current()["canonical_revision_id"]==revision
    with runtime.repo.connect() as conn:assert conn.execute("SELECT delivery_status FROM publication_events").fetchone()["delivery_status"]=="pending"


def test_expired_final_outbox_claim_is_dead_lettered(runtime,monkeypatch):
    from autodata_enrichment import outbox
    runtime.ingest_to_publication("bankone");runtime.stop_workers()
    for name,value in runtime.env.items():monkeypatch.setenv(name,value)
    first=outbox._claim_next_event(3)
    with runtime.repo.connect() as conn:conn.execute("UPDATE publication_events SET delivery_attempts=3,delivery_lease_expires_at=clock_timestamp()-interval '1 second'")
    assert outbox._claim_next_event(3) is None
    with runtime.repo.connect() as conn:assert conn.execute("SELECT delivery_status,delivery_attempts FROM publication_events").fetchone()=={"delivery_status":"dead_letter","delivery_attempts":3}


def test_crash_after_actual_model_request_records_ambiguous_and_bounded_replay(runtime):
    runtime.model.delay=1;runtime.ensure();runtime.start_workers(1)
    runtime.wait_for(lambda:runtime.model.calls==1)
    job=runtime.current_job_id();runtime.kill_worker();runtime.expire_lease(job)
    runtime.model.delay=0;runtime.start_workers(2)
    runtime.await_publication();runtime.stop_workers()
    assert runtime.counters()["source"]==1 and runtime.counters()["model"]==2
    with runtime.repo.connect() as conn:
        assert [r["status"] for r in conn.execute("SELECT status FROM canonical_article_rewrite_attempts ORDER BY created_at").fetchall()]==["ambiguous","succeeded"]
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]==1


def test_stale_worker_after_source_io_cannot_commit_or_publish(runtime):
    runtime.ensure();runtime.pause("before_source_commit");runtime.start_workers(1);runtime.await_barrier()
    job=runtime.current_job_id();runtime.expire_lease(job)
    # The second process is the new lease owner. The paused old process has
    # already uploaded bytes, but its subsequent SQL write is fenced.
    old_barrier=runtime.barrier;runtime.barrier=None;runtime.start_workers(1)
    revision=runtime.await_publication();old_barrier[2].set()
    runtime.stop_workers()
    assert runtime.read_current()["canonical_revision_id"]==revision
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_source_observations").fetchone()["n"]==1
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]==1


def test_real_s3_required_upload_failure_keeps_previous_publication(runtime):
    old=runtime.ingest_to_publication("bankone");runtime.stop_workers()
    runtime.change_fixture_body(b"<p>Remove the cover.</p>")
    runtime.env["AUTODATA_SOURCE_BUCKET"]="fixture-missing-"+uuid4().hex
    runtime.refresh();runtime.start_workers(2);runtime.await_phase("failed");runtime.stop_workers()
    state=runtime.read_current()
    assert state["canonical_revision_id"]==old and state["content_origin"]=="canonical"
    assert state["processing_error_code"]=="ASSET_STORAGE_UNAVAILABLE"
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_source_revisions").fetchone()["n"]==1
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]==1


def test_real_s3_optional_asset_failure_retains_readable_source_and_position(runtime):
    from autodata_ingestion.worker import ArticleObjectStore
    from autodata_ingestion.article_lifecycle import run_article_job
    from autodata_ingestion.source_job_persistence import claim_source_job
    from psycopg.types.json import Jsonb
    provider=runtime.servers["bankone"]
    provider.body(b'<p>Remove the pump.</p><img data-resource-ref="figure" src="https://provider.invalid/image">',assets=["figure"])
    provider.body(b"fixture-image","image/png",ref="figure",kind="asset")
    with runtime.repo.connect() as conn:
        descriptor=conn.execute("SELECT descriptor FROM canonical_articles WHERE canonical_article_id=%s",(runtime.article_id,)).fetchone()["descriptor"]
        descriptor["asset_resource_refs"]=["figure"]
        conn.execute("UPDATE canonical_articles SET descriptor=%s WHERE canonical_article_id=%s",(Jsonb(descriptor),runtime.article_id))
    missing=ArticleObjectStore(endpoint="minio:9000",access_key="fixture",secret_key="fixture",bucket="fixture-missing-"+uuid4().hex)
    class SelectiveStore:
        def put_object(self,key,payload,media_type):
            (missing if media_type=="image/png" else runtime.objects).put_object(key,payload,media_type)
    runtime.ensure();lease=claim_source_job(runtime.repo,worker_id=uuid4())
    model = runtime.terra_client()
    run_article_job(runtime.repo,lease,registry=runtime.registry,object_store=SelectiveStore(),model_client=model)
    state=runtime.read_current()
    assert state["availability"]=="available"
    assert state["document"]["blocks"][1]["type"]=="image" and state["document"]["blocks"][1]["status"]=="unavailable"
    with runtime.repo.connect() as conn:
        source=conn.execute("SELECT resource_manifest,projection_status FROM canonical_article_source_revisions").fetchone()
        assert source["projection_status"]=="partial"
        asset=next(item for item in source["resource_manifest"] if item["role"]=="asset")
        assert asset["failure_code"]=="ASSET_STORAGE_UNAVAILABLE" and "sha256" not in asset


def relay_paused_after_ack(env, arrived, release):
    import os
    from autodata_enrichment.outbox import relay_pending_events
    os.environ.clear();os.environ.update(env)
    def pause(point,event):
        if point=="after_broker_ack":
            arrived.set()
            if not release.wait(15):raise AssertionError("relay barrier timed out")
    asyncio.run(relay_pending_events(limit=1,hooks=pause,nats_url="nats://nats:4222"))


def test_relay_process_death_after_real_broker_ack_replays_same_event(runtime,monkeypatch):
    import multiprocessing
    from autodata_enrichment import outbox
    runtime.ingest_to_publication("banktwo");runtime.stop_workers()
    for name,value in runtime.env.items():monkeypatch.setenv(name,value)
    ctx=multiprocessing.get_context("spawn");arrived=ctx.Event();release=ctx.Event()
    relay=ctx.Process(target=relay_paused_after_ack,args=(runtime.env,arrived,release))
    relay.start()
    try:
        assert arrived.wait(10)
        with runtime.repo.connect() as conn:
            before=conn.execute("SELECT publication_event_id,idempotency_key,delivery_status FROM publication_events").fetchone()
        assert before["delivery_status"]=="processing"
        relay.kill();relay.join(3)
        with runtime.repo.connect() as conn:conn.execute("UPDATE publication_events SET delivery_lease_expires_at=clock_timestamp()-interval '1 second'")
        result=asyncio.run(outbox.relay_pending_events(limit=1,nats_url="nats://nats:4222"))
        assert result["published"]==1
        with runtime.repo.connect() as conn:
            after=conn.execute("SELECT publication_event_id,idempotency_key,delivery_status,delivery_attempts FROM publication_events").fetchone()
        assert after=={**before,"delivery_status":"published","delivery_attempts":2}
    finally:
        if relay.is_alive():relay.kill();relay.join(3)


def scoped_runtime_article(runtime):
    from lifecycle_support import seed_configuration
    from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    configuration=seed_configuration(runtime.repo,runtime.vehicle)
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE vehicle_configurations SET trim='Touring',engine_displacement_l=2.0 WHERE vehicle_configuration_id=%s",(configuration,))
        conn.execute("UPDATE vehicle_identity_bases SET body_style='Sedan',drivetrain='AWD' WHERE vehicle_id=%s",(runtime.vehicle,))
    ensure_article_catalog_jobs(runtime.repo,vehicle_id=runtime.vehicle,vehicle_configuration_id=configuration)
    for _ in range(2):
        assert run_article_worker_once(runtime.repo,worker_id=uuid4(),registry=runtime.registry,object_store=runtime.objects,model_client=None)
    with runtime.repo.connect() as conn:
        # These existing applicability tests explicitly exercise the v1 lane.
        conn.execute("UPDATE canonical_articles SET target_rewrite_profile_version='technical-prose-v1' WHERE vehicle_configuration_id=%s",(configuration,))
        runtime.article_id=conn.execute("SELECT canonical_article_id FROM canonical_articles WHERE vehicle_configuration_id=%s AND provider_slug='bankone'",(configuration,)).fetchone()["canonical_article_id"]
    return configuration


@pytest.mark.parametrize(("fail_after_preview", "preview_lock_timeout"), [
    (False, False), (True, False), (False, True),
])
def test_workshop_source_preview_while_optional_asset_is_held(runtime, monkeypatch, fail_after_preview, preview_lock_timeout):
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from hashlib import sha256
    from io import BytesIO
    import json
    from threading import Event
    from PIL import Image
    from psycopg.errors import LockNotAvailable
    from autodata_ingestion import article_lifecycle_store
    from autodata_ingestion.article_lifecycle import run_article_worker_once

    scoped_runtime_article(runtime)
    html = (
        b"<h2>Pump service</h2><ol start='3'><li>Remove the pump.</li>"
        b"<li><img data-resource-ref='fixture-private-ref' img_name='fixture-private-image-name' "
        b"src='https://fixture.invalid/private.png'>Inspect the seal.</li></ol>"
    )
    png = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(png, format="PNG")
    connector = runtime.servers["bankone"]
    connector.body(html, assets=["fixture-private-ref"])
    connector.body(png.getvalue(), "image/png", ref="fixture-private-ref", kind="asset")
    job = runtime.ensure()
    preview_store = article_lifecycle_store.store_source_body_preview
    preview_writes = []

    class LockTimeoutRepository:
        def connect(self):
            conn = runtime.repo.connect()
            conn.execute("SET LOCAL lock_timeout='100ms'")
            return conn

    def store_preview(repo, lease, context, resource, document):
        preview_writes.append(lease.token)
        if preview_lock_timeout and len(preview_writes) == 1:
            with runtime.repo.connect() as blocker:
                blocker.execute("SELECT 1 FROM canonical_articles WHERE canonical_article_id=%s FOR UPDATE",
                                (runtime.article_id,))
                with pytest.raises(LockNotAvailable) as timed_out:
                    preview_store(LockTimeoutRepository(), lease, context, resource, document)
                raise timed_out.value
        return preview_store(repo, lease, context, resource, document)

    monkeypatch.setattr(article_lifecycle_store, "store_source_body_preview", store_preview)
    asset_read = Event()
    release_asset = Event()
    client = runtime.registry["bankone"]
    uploads = Counter()
    put_object = runtime.objects.put_object

    class HeldAssetConnector:
        provider = "bankone"

        def read_resource(self, ref, **kwargs):
            if ref == "fixture-private-ref":
                asset_read.set()
                assert release_asset.wait(8)
            return client.read_resource(ref, **kwargs)

    def count_upload(key, payload, media_type):
        uploads[sha256(payload).hexdigest()] += 1
        return put_object(key, payload, media_type)

    def stop_before_full_source(point):
        if fail_after_preview and point == "before_source_commit":
            raise ValueError("SOURCE_PREVIEW_FIXTURE_FAILURE")

    monkeypatch.setattr(runtime.objects, "put_object", count_upload)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(
            run_article_worker_once, runtime.repo, worker_id=uuid4(), job_id=job.job_id,
            registry={"bankone": HeldAssetConnector()}, object_store=runtime.objects,
            model_client=None, hooks=stop_before_full_source,
        )
        try:
            if not asset_read.wait(5):
                if pending.done():
                    pending.result()
                pytest.fail(runtime.diagnostics())
            assert not pending.done()
            assert len(preview_writes) == (2 if preview_lock_timeout else 1)
            assert len(set(preview_writes)) == 1
            assert uploads == {sha256(html).hexdigest(): 1}
            with runtime.repo.connect() as conn:
                row = conn.execute("""
                    SELECT j.source_revision_id,j.checkpoint->'source_body_preview' AS preview,
                           a.descriptor_source_snapshot_id::text AS descriptor_snapshot_id
                    FROM source_fetch_jobs j JOIN canonical_articles a USING(canonical_article_id)
                    WHERE j.source_fetch_job_id=%s
                    """, (job.job_id,)).fetchone()
                assert row["source_revision_id"] is None
                preview = row["preview"]
                assert set(preview) == {"snapshot_id", "descriptor_snapshot_id", "document"}
                assert preview["descriptor_snapshot_id"] == row["descriptor_snapshot_id"]
                assert conn.execute(
                    "SELECT content_sha256 FROM source_snapshots WHERE source_snapshot_id=%s",
                    (preview["snapshot_id"],),
                ).fetchone()["content_sha256"] == sha256(html).hexdigest()
            heading, ordered = preview["document"]["blocks"]
            assert heading["text"] == "Pump service"
            assert ordered["start"] == 3
            assert ordered["items"][0] == "Remove the pump."
            image, instruction = ordered["items"][1]["blocks"]
            assert image["unavailable_reason"] == "SOURCE_MEDIA_PENDING"
            assert instruction["text"] == "Inspect the seal."
            preview_json = json.dumps(preview)
            assert "fixture-private-" not in preview_json
            assert "fixture.invalid" not in preview_json
        finally:
            release_asset.set()
        assert pending.result(timeout=10)

    assert uploads == {sha256(html).hexdigest(): 1, sha256(png.getvalue()).hexdigest(): 1}
    assert runtime.counters()["source"] == 1
    with runtime.repo.connect() as conn:
        final = conn.execute("""
            SELECT checkpoint->'source_body_preview' AS preview,j.error_code,
                   s.source_document,s.source_images,s.body_source_snapshot_id::text AS snapshot_id
            FROM source_fetch_jobs j LEFT JOIN canonical_article_source_revisions s USING(source_revision_id)
            WHERE source_fetch_job_id=%s
            """, (job.job_id,)).fetchone()
    if fail_after_preview:
        assert final["error_code"] == "SOURCE_PREVIEW_FIXTURE_FAILURE"
        assert final["preview"] == preview and final["source_document"] is None
    else:
        assert final["preview"] is None and final["snapshot_id"] == preview["snapshot_id"]
        assert final["source_images"][0]["content_sha256"] == sha256(png.getvalue()).hexdigest()
        final_image, final_instruction = final["source_document"]["blocks"][1]["items"][1]["blocks"]
        assert final_image["status"] == "available"
        assert final_instruction["text"] == "Inspect the seal."


@pytest.mark.parametrize("field,value,scoped",[("year",1999,False),("model_year",1999,False),("trim","Different",True),("engine_displacement_l",5.0,True),("drivetrain","RWD",True),("body_style","Coupe",True),("configuration","Different 5.0L RWD",True)])
def test_actual_worker_rejects_wrong_year_aliases_and_configuration(runtime,field,value,scoped):
    import json
    if scoped:scoped_runtime_article(runtime)
    runtime.servers["bankone"].body(json.dumps({"vehicle":{field:value},"body":"Remove the pump."}).encode(),"application/json")
    runtime.ensure();runtime.start_workers(2)
    runtime.wait_for(lambda:runtime.read_current()["processing_state"] in {"needs_review","completed"})
    runtime.stop_workers()
    state=runtime.read_current()
    assert state["processing_state"]=="needs_review"
    assert state["processing_error_code"]=="WRONG_APPLICABILITY" and state["canonical_revision_id"] is None
    assert runtime.counters()["model"]==0
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]==0
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_source_observations").fetchone()["n"]==0


def test_matching_scoped_applicability_persists_actual_context_for_replay(runtime):
    import json
    from autodata_ingestion.article_lifecycle_store import load_source_revision
    configuration=scoped_runtime_article(runtime)
    facts={"year":2024,"model_year":2024,"trim":"Touring","engine_displacement_l":2.0,"body_style":"Sedan","drivetrain":"AWD","configuration":"Touring 2.0L AWD"}
    runtime.servers["bankone"].body(json.dumps({"vehicle":facts,"body":"Remove the pump."}).encode(),"application/json")
    runtime.ensure();runtime.start_workers(2);runtime.await_publication();runtime.stop_workers()
    source_id=runtime.read_current()["source_revision_id"]
    source=load_source_revision(runtime.repo,source_id)
    assert {name:source.vehicle[name] for name in facts}==facts
    assert source.context.key.vehicle_configuration_id==configuration
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE vehicle_configurations SET trim='Changed later' WHERE vehicle_configuration_id=%s",(configuration,))
    assert load_source_revision(runtime.repo,source_id).vehicle==source.vehicle


# Kept local because the immutable v1 fixture server is deliberately unchanged.
# This real HTTP stub exercises Chat Completions and records both profile prompts.
from contextlib import contextmanager


@contextmanager
def operation_model():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from types import SimpleNamespace
    import json
    import time
    model = SimpleNamespace(calls=0, prompts=[], mode="valid", delay=0)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer fixture-model":
                self.send_error(401); return
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = json.loads(payload["messages"][-1]["content"])
            model.calls += 1; model.prompts.append(prompt)
            time.sleep(model.delay)
            if model.mode == "transport":
                self.send_error(503); return
            response = {"operations": [{key: op[key] for key in ("block_id", "path", "operation_id")}
                                       for op in prompt["plan"]["operations"]]}
            if model.mode == "unsafe": response["operations"][0]["text"] = "invented"
            raw = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(response)}}]}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw))); self.end_headers()
            try: self.wfile.write(raw)
            except BrokenPipeError: pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True); thread.start()
    model.url = f"http://127.0.0.1:{server.server_port}/v1"
    try: yield model
    finally: server.shutdown(); server.server_close(); thread.join()


def target_v2(runtime, body=None):
    from autodata_ingestion.source_job_persistence import refresh_article_job
    model = runtime.stack.enter_context(operation_model())
    runtime.model = model
    runtime.env["AUTODATA_TEST_OPENAI_URL"] = model.url
    if body is not None: runtime.change_fixture_body(body)
    return refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="explicit v2 target",
                               rewrite_profile_version="technical-prose-v2")


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
def test_v2_explicit_refresh_preserves_v1_and_warm_restart_has_zero_calls(runtime, provider):
    from autodata_ingestion.source_job_persistence import ensure_article_job, refresh_article_job
    old = runtime.ingest_to_publication(provider); runtime.stop_workers()
    with runtime.repo.connect() as conn:
        original = conn.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s", (old,)).fetchone()
    runtime.reset_counters(); target_v2(runtime)
    assert runtime.read_current()["content_origin"] == "source"
    runtime.start_workers(2); new = runtime.await_publication(); runtime.stop_workers()
    assert new != old and runtime.read_current()["body"] == "The pump is to be removed."
    assert runtime.read_current()["review_status"] == "UNREVIEWED"
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}
    other = "banktwo" if provider == "bankone" else "bankone"
    assert runtime.servers[other].calls == []
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s", (old,)).fetchone() == original
        revisions = conn.execute("SELECT transformation_key,rewrite_profile_version FROM canonical_article_revisions").fetchall()
        assert len({r["transformation_key"] for r in revisions}) == 2
        assert {r["rewrite_profile_version"] for r in revisions} == {"technical-prose-v1", "technical-prose-v2"}
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 2
    owner = runtime.current_job_id()
    with runtime.repo.connect() as conn:
        owner_before = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (owner,)).fetchone()
    refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="same source and v2", rewrite_profile_version="technical-prose-v2")
    runtime.start_workers(2); runtime.await_phase("completed"); runtime.stop_workers()
    assert runtime.read_current()["canonical_revision_id"] == new and runtime.model.calls == 1
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (owner,)).fetchone() == owner_before
        inspection = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (runtime.current_job_id(),)).fetchone()
        assert inspection["checkpoint"]["reused_transformation_job_id"] == str(owner)
        assert inspection["checkpoint"]["reused_published_revision_id"] == str(new)
        assert inspection["transformation_key"] is None
    owner = runtime.current_job_id()  # Reader tracks the completed observation job.
    runtime.restart_workers(); runtime.reset_counters()
    for _ in range(100):
        assert runtime.read_current()["canonical_revision_id"] == new
        assert ensure_article_job(runtime.repo, runtime.article_id, normalization_version="ordered-article-v1",
                                  rewrite_profile_version="technical-prose-v2").job_id == owner
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 0}


def bind_fixture_diagram(runtime, provider, html):
    import json
    from io import BytesIO
    from PIL import Image

    mime = "text/html"
    body = html.encode()
    if provider == "banktwo":
        mime = "application/hal+json"
        body = json.dumps({"_embedded": {"data": {"article": {"content": html}}}}).encode()
    with BytesIO() as output:
        Image.new("RGB", (16, 12), "green").save(output, format="PNG")
        figure = output.getvalue()
    runtime.servers[provider].body(
        body, mime, assets=["diagram"],
        asset_bindings=[{"source_url": "/fixture/diagram.png", "resource_ref": "diagram"}],
    )
    runtime.servers[provider].body(figure, "image/png", ref="diagram", kind="asset")
    return figure


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
def test_v2_v1_ineligible_prose_renders_full_document_and_preserves_media(runtime, provider, available):
    from hashlib import sha256

    runtime.article_id = runtime.articles[provider]
    html = (
        '<p>Inspect the pump.</p><p>Tighten the bolts to 25 Nm.</p><p>Do not start the engine.</p>'
        '<table><tr><td>25 Nm</td></tr></table><img src="/fixture/diagram.png">'
    )
    if available:
        figure = bind_fixture_diagram(runtime, provider, html)
    else:
        runtime.change_fixture_body(html.encode())
    target_v2(runtime)
    runtime.start_workers(2)
    if available:
        runtime.await_publication()
    else:
        runtime.await_phase("needs_review")
    runtime.stop_workers()
    state = runtime.read_current()
    if available:
        assert state["canonical_revision_id"] and "The pump is to be inspected." in state["body"]
        assert "The bolts are to be tightened to 25 Nm." in state["body"]
    else:
        # The missing image leaves just four of the five blocks formatted.
        assert state["processing_error_code"] == "REWRITE_LAYOUT_BELOW_90"
        assert state["canonical_revision_id"] is None and state["content_origin"] == "source"
    with runtime.repo.connect() as conn:
        row = conn.execute("SELECT * FROM canonical_article_revisions").fetchone()
        source, candidate = row["normalized_source_document"], row["canonical_document"]
        assert candidate["blocks"][2:] == source["blocks"][2:]
        if available:
            assert candidate["blocks"][-1]["content_sha256"] == sha256(figure).hexdigest()
        else:
            assert row["status"] == "validated" and row["published_at"] is None
            assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 0
        assert row["validation_report"]["changed_clauses"] == 2
        assert row["validation_report"]["complete_rewrite"]
        assert row["validation_report"]["grammar_version"] == "complete-directive-v2"
        attempt = conn.execute("SELECT * FROM canonical_article_rewrite_attempts").fetchone()
        assert attempt["profile_version"] == "technical-prose-v2" and set(attempt["response"]) == {"operations"}
    assert runtime.counters() == {"source": 1, "asset": int(available), "model": 1, "schedule": 1}


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
def test_v2_unsupported_article_never_dispatches_and_retains_readable_source(runtime, provider):
    runtime.article_id = runtime.articles[provider]
    target_v2(runtime, b"<p>Inspect the pump.</p><p>The cover provides access.</p>")
    runtime.start_workers(2); runtime.await_phase("needs_review"); runtime.stop_workers()
    state = runtime.read_current()
    assert state["content_origin"] == "source" and "The cover provides access." in state["body"]
    assert state["processing_error_code"] == "REWRITE_UNSUPPORTED_PROSE" and not state["retryable"]
    assert runtime.model.calls == 0
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 0


@pytest.mark.parametrize("point", ["after_source_commit", "after_model_dispatch", "after_model_result_commit", "inside_publication"])
def test_v2_process_death_recovers_saved_stage_with_one_publication(runtime, point):
    target_v2(runtime, b"<p>Inspect the pump.</p>")
    runtime.pause(point); runtime.start_workers(1); runtime.await_barrier()
    job = runtime.current_job_id(); runtime.kill_worker(); runtime.expire_lease(job)
    runtime.barrier = None; runtime.start_workers(2); runtime.await_publication(); runtime.stop_workers()
    assert runtime.counters()["source"] == 1 and runtime.counters()["model"] == 1
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 1
        attempts = conn.execute("SELECT status FROM canonical_article_rewrite_attempts ORDER BY created_at").fetchall()
        assert [a["status"] for a in attempts] == (["ambiguous", "succeeded"] if point == "after_model_dispatch" else ["succeeded"])


def test_v2_exhausted_same_source_refresh_does_not_reset_budget(runtime):
    from autodata_ingestion.source_job_persistence import refresh_article_job
    target_v2(runtime, b"<p>Inspect the pump.</p>"); runtime.model.mode = "transport"
    runtime.start_workers(2)
    for claim in range(1, 4):
        def reached():
            with runtime.repo.connect() as conn:
                row = conn.execute("SELECT retry_count,status FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (runtime.current_job_id(),)).fetchone()
            return row["retry_count"] == claim and row["status"] in {"failed", "dead_letter"}
        runtime.wait_for(reached)
        if claim < 3: runtime.make_due()
    runtime.stop_workers()
    with runtime.repo.connect() as conn:
        owner = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (runtime.current_job_id(),)).fetchone()
    runtime.reset_counters()
    refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="same exhausted v2", rewrite_profile_version="technical-prose-v2")
    runtime.start_workers(2); runtime.wait_for(lambda: runtime.current_job_id() == owner["source_fetch_job_id"]); runtime.stop_workers()
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 0, "schedule": 1}
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (owner["source_fetch_job_id"],)).fetchone() == owner


def test_v2_invalid_selector_stays_source_readable_with_failed_bound_attempt(runtime):
    target_v2(runtime, b"<p>Inspect the pump.</p>"); runtime.model.mode = "unsafe"
    runtime.start_workers(2); runtime.await_phase("needs_review"); runtime.stop_workers()
    state = runtime.read_current()
    assert state["body"] == "Inspect the pump." and state["content_origin"] == "source"
    assert state["processing_error_code"] == "REWRITE_OPERATION_MISMATCH"
    with runtime.repo.connect() as conn:
        attempt = conn.execute("SELECT status,error_code FROM canonical_article_rewrite_attempts").fetchone()
        assert attempt == {"status": "failed", "error_code": "REWRITE_OPERATION_MISMATCH"}
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 0


def test_v2_actual_request_ambiguity_uses_bounded_replay(runtime):
    target_v2(runtime, b"<p>Inspect the pump.</p>"); runtime.model.delay = 1
    runtime.start_workers(1); runtime.wait_for(lambda: runtime.model.calls == 1)
    job = runtime.current_job_id(); runtime.kill_worker(); runtime.expire_lease(job)
    runtime.model.delay = 0; runtime.start_workers(2); runtime.await_publication(); runtime.stop_workers()
    assert runtime.counters()["source"] == 1 and runtime.counters()["model"] == 2
    with runtime.repo.connect() as conn:
        assert [r["status"] for r in conn.execute("SELECT status FROM canonical_article_rewrite_attempts ORDER BY created_at").fetchall()] == ["ambiguous", "succeeded"]
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 1


def test_v2_changed_source_refresh_rejects_stale_publisher_and_keeps_old_revision(runtime):
    from autodata_ingestion.source_job_persistence import claim_source_job, refresh_article_job, LeaseLost
    from autodata_ingestion import article_lifecycle_store as store
    from autodata_ingestion.procedure_rewrite import validate_article_rewrite
    target_v2(runtime, b"<p>Inspect the pump.</p>")
    runtime.pause("after_model_result_commit"); runtime.start_workers(1); runtime.await_barrier()
    job = runtime.current_job_id(); runtime.kill_worker(); runtime.expire_lease(job)
    lease = claim_source_job(runtime.repo, worker_id=uuid4())
    candidate = store.load_candidate(runtime.repo, lease)
    validation = validate_article_rewrite(candidate["normalized_source_document"], candidate["canonical_document"], profile_version="technical-prose-v2")
    store.store_validation(runtime.repo, lease, validation)
    store.publish_article_revision(runtime.repo, lease, candidate["canonical_article_revision_id"])
    runtime.change_fixture_body(b"<p>Clean the cover.</p>")
    refresh_article_job(runtime.repo, runtime.article_id, actor="fixture", reason="changed v2 source", rewrite_profile_version="technical-prose-v2")
    with pytest.raises(LeaseLost):
        store.publish_article_revision(runtime.repo, lease, candidate["canonical_article_revision_id"])
    with runtime.repo.connect() as conn:
        before = conn.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s", (candidate["canonical_article_revision_id"],)).fetchone()
    runtime.pause("after_source_commit"); runtime.start_workers(1); runtime.await_barrier()
    assert runtime.read_current()["content_origin"] == "source"
    assert runtime.read_current()["canonical_revision_id"] is None
    runtime.release("after_source_commit"); new = runtime.await_publication(); runtime.stop_workers()
    assert new != candidate["canonical_article_revision_id"]
    assert runtime.read_current()["body"] == "The cover is to be cleaned."
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s", (candidate["canonical_article_revision_id"],)).fetchone() == before
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 2


def projection_capture(runtime, lease):
    from autodata_ingestion.article_lifecycle import _capture_context
    from autodata_ingestion.source_article_capture import capture_source_article
    return capture_source_article(_capture_context(runtime.repo, lease),
                                  registry=runtime.registry, object_store=runtime.objects)


@pytest.mark.parametrize("terminal", [False, True])
def test_projection_v2_append_isolates_historical_results(runtime, monkeypatch, terminal):
    from dataclasses import replace
    from autodata_ingestion import source_article_capture as capture_module
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.article_lifecycle_store import load_source_revision, store_captured_source
    from autodata_ingestion.source_job_persistence import claim_source_job, fail_source_job, LeaseLost
    original_capture = capture_module.capture_source_article
    monkeypatch.setattr(capture_module, "capture_source_article", lambda *a, **kw:
                        replace(original_capture(*a, **kw), projection_version="source-projection-v1"))
    model = None if terminal else runtime.terra_client()
    runtime.ensure()
    assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
                                   object_store=runtime.objects, model_client=model)
    old_state = runtime.read_current()
    old_id, old_job = old_state["source_revision_id"], runtime.current_job_id()
    old = load_source_revision(runtime.repo, old_id)
    assert old.projection_version == "source-projection-v1"
    assert (old_state["canonical_revision_id"] is None) == terminal
    with runtime.repo.connect() as conn:
        preserved = {table: conn.execute("SELECT * FROM " + table).fetchall() for table in (
            "canonical_article_source_revisions", "canonical_article_source_observations",
            "canonical_article_revisions", "publication_events")}
        owner = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (old_job,)).fetchone()
    monkeypatch.setattr(capture_module, "capture_source_article", original_capture)
    runtime.refresh()
    lease = claim_source_job(runtime.repo, worker_id=uuid4())
    captured = projection_capture(runtime, lease)
    new_id = store_captured_source(runtime.repo, lease, captured)
    new = load_source_revision(runtime.repo, new_id)
    assert new_id != old_id and new.projection_version == "source-projection-v2"
    assert new.source_fingerprint == old.source_fingerprint
    assert new.body_source_snapshot_id == old.body_source_snapshot_id
    assert new.resource_manifest == old.resource_manifest
    assert runtime.read_current()["content_origin"] == "source"
    assert runtime.read_current()["canonical_revision_id"] is None
    with runtime.repo.connect() as conn:
        new_job = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()
        assert new_job["transformation_key"] != owner["transformation_key"]
        assert conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (old_job,)).fetchone() == owner
        for table, before in preserved.items():
            after = conn.execute("SELECT * FROM " + table).fetchall()
            assert all(row in after for row in before)
    fail_source_job(runtime.repo, lease, code="FIXTURE_TERMINAL", retryable=False)
    runtime.refresh(); repeat = claim_source_job(runtime.repo, worker_id=uuid4())
    assert store_captured_source(runtime.repo, repeat, projection_capture(runtime, repeat)) == new_id
    with pytest.raises(LeaseLost):
        store_captured_source(runtime.repo, lease, captured)
    runtime.refresh(); downgrade = claim_source_job(runtime.repo, worker_id=uuid4())
    with runtime.repo.connect() as conn:
        before = conn.execute("SELECT count(*) AS n FROM canonical_article_source_observations").fetchone()["n"]
    with pytest.raises(ValueError, match="downgrade"):
        store_captured_source(runtime.repo, downgrade, replace(captured, projection_version="source-projection-v1"))
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_source_observations").fetchone()["n"] == before
        assert conn.execute("SELECT transformation_key FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (downgrade.job_id,)).fetchone()["transformation_key"] is None


def test_unknown_projection_rejected_before_any_persistence(runtime):
    from dataclasses import replace
    from autodata_ingestion.article_lifecycle_store import store_captured_source
    from autodata_ingestion.source_job_persistence import claim_source_job
    runtime.ensure(); lease = claim_source_job(runtime.repo, worker_id=uuid4())
    captured = projection_capture(runtime, lease)
    with runtime.repo.connect() as conn:
        before = {t: conn.execute("SELECT count(*) AS n FROM " + t).fetchone()["n"] for t in
                  ("canonical_article_source_revisions", "canonical_article_source_observations", "source_snapshots")}
    with pytest.raises(ValueError, match="unsupported source projection"):
        store_captured_source(runtime.repo, lease, replace(captured, projection_version="future"))
    with runtime.repo.connect() as conn:
        assert {t: conn.execute("SELECT count(*) AS n FROM " + t).fetchone()["n"] for t in before} == before


# Reuse the synthetic nine-leaf captured-source failed-attempt fixture.
# Worker subprocesses prepend scripts/dev, which contains another module with
# this basename. Bind these fixture functions to their exact file instead.
import importlib.util
from pathlib import Path
_recovery_spec = importlib.util.spec_from_file_location(
    'article_recovery_fixtures', Path(__file__).with_name('test_article_content_review.py'))
_recovery_fixtures = importlib.util.module_from_spec(_recovery_spec)
_recovery_spec.loader.exec_module(_recovery_fixtures)
failed_draft = _recovery_fixtures.failed_draft
recovery_snapshot = _recovery_fixtures.recovery_snapshot
from test_source_article_capture import capture_fixture


@pytest.mark.parametrize('failed_draft',['current','legacy'],indirect=True)
def test_failed_intro_correction_publishes_same_revision_without_model_calls(failed_draft):
    from autodata_ingestion import article_content_review as review
    from autodata_ingestion import article_lifecycle_store as store
    from autodata_ingestion.article_lifecycle import run_article_job
    from autodata_ingestion.source_job_persistence import claim_source_job
    args = failed_draft
    repo = args['repo']
    before = recovery_snapshot(repo)
    revision = before['canonical_article_revisions'][0]['canonical_article_revision_id']
    receipt = review.record_failed_correction(**args)
    # Before independent full review the worker cannot claim the saved draft.
    assert claim_source_job(repo,worker_id=uuid4()) is None
    assert store.load_article_state(repo,before['canonical_articles'][0]['canonical_article_id'])['content_origin'] == 'source'
    normal = {key:args[key] for key in ('repo','allowlist','rationale')}
    review.record_review(**normal,expected=receipt['bindings'],reviewer_id='bob',decision='APPROVED',full_content_reviewed=True)
    class ForbiddenModel:
        def complete_json(self,prompt):
            raise AssertionError('saved-candidate resume called model')
    class ForbiddenRegistry(dict):
        def __getitem__(self,key):
            raise AssertionError('saved-candidate resume fetched source')
    lease = claim_source_job(repo,worker_id=uuid4())
    assert lease is not None
    def fail_publication(point):
        if point == 'inside_publication': raise RuntimeError('fixture publication rollback')
    with pytest.raises(RuntimeError,match='fixture publication rollback'):
        store.publish_article_revision(repo,lease,revision,hooks=fail_publication)
    assert store.load_article_state(repo,before['canonical_articles'][0]['canonical_article_id'])['content_origin'] == 'source'
    with repo.connect() as conn:
        assert conn.execute('SELECT count(*) AS n FROM publication_events').fetchone()['n']==0
    run_article_job(repo,lease,registry=ForbiddenRegistry(),object_store=None,model_client=ForbiddenModel())
    after = recovery_snapshot(repo)
    assert after['source_fetch_jobs'][0]['status'] == 'completed'
    assert after['canonical_article_rewrite_attempts'] == before['canonical_article_rewrite_attempts']
    assert after['source_fetch_jobs'][0]['retry_count'] == 2
    assert after['source_fetch_jobs'][0]['max_attempts'] == before['source_fetch_jobs'][0]['max_attempts']
    assert 'rewrite_error_code' not in after['source_fetch_jobs'][0]['checkpoint']
    assert len(after['canonical_article_revisions']) == len(after['publication_events']) == 1
    assert after['canonical_article_revisions'][0]['canonical_article_revision_id'] == revision
    assert after['canonical_articles'][0]['current_canonical_revision_id'] == revision
    for _ in range(5):
        assert store.load_article_state(repo,before['canonical_articles'][0]['canonical_article_id'])['canonical_revision_id'] == revision
        assert claim_source_job(repo,worker_id=uuid4()) is None
    assert recovery_snapshot(repo) == after


def test_uncorrected_failed_intro_still_stops_at_active_worker_error(failed_draft):
    from autodata_ingestion.article_lifecycle import run_article_job
    from autodata_ingestion.source_job_persistence import claim_source_job
    args=failed_draft;repo=args['repo']
    before=recovery_snapshot(repo)
    # A fenced fixture resume proves the existing worker guard still rejects it.
    with repo.connect() as conn:
        conn.execute("UPDATE source_fetch_jobs SET status='pending'")
    lease=claim_source_job(repo,worker_id=uuid4())
    class ForbiddenModel:
        def complete_json(self,prompt): raise AssertionError('unexpected model call')
    run_article_job(repo,lease,registry={},object_store=None,model_client=ForbiddenModel())
    after=recovery_snapshot(repo)
    assert after['source_fetch_jobs'][0]['checkpoint']['rewrite_error_code']=='REWRITE_TECHNICAL_MUTATION'
    assert after['source_fetch_jobs'][0]['status']=='needs_review'
    assert after['canonical_article_rewrite_attempts']==before['canonical_article_rewrite_attempts']
    assert after['canonical_article_revisions']==before['canonical_article_revisions']
    assert after['canonical_article_reviews']==after['publication_events']==[]
    assert after['canonical_articles'][0]['current_canonical_revision_id'] is None


def automatic_runtime(runtime, provider, *, introduction="This procedure describes removing the pump."):
    """Exercise actual CLI/HTTP transport using an automatic-profile fixture model."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from types import SimpleNamespace
    from autodata_ingestion.source_job_persistence import ensure_article_job
    model = SimpleNamespace(calls=0, mode="valid", retained_texts=())
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer fixture-model":
                self.send_error(401); return
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = json.loads(payload["messages"][-1]["content"])
            model.calls += 1
            replacements = [{"block_id":slot["block_id"],"path":slot["path"],"action":"rewrite",
                "text":slot["text"].replace("Remove", "Take off"),"reason":""} for slot in prompt["slots"]]
            if model.mode in {"copy", "unsafe"}:
                for slot, row in zip(prompt["slots"], replacements):
                    row["text"] = "First, " + slot["text"] if model.mode == "copy" else "Reconnect the battery."
            if model.mode == "explicit_rewrite":
                original, replacement = model.explicit_rewrite
                assert tuple(slot["text"] for slot in prompt["slots"]) == (original, *model.retained_texts)
                replacements[0]["text"] = replacement
                for slot, row in zip(prompt["slots"][1:], replacements[1:], strict=True):
                    assert slot["required_action"] == "retain"
                    row.update(action="retain", reason="Preserve exact source wording.")
            if model.mode == "explicit_specification":
                original, mutation = model.explicit_specification
                assert [slot["text"] for slot in prompt["slots"]] == ["Remove the pump.", original]
                assert prompt["slots"][1]["required_action"] == "retain"
                if mutation is None:
                    replacements[1].update(action="retain", text=original, reason="Preserve the exact specification.")
                else:
                    replacements[1]["text"] = mutation
            result = {"introduction":introduction,"replacements":replacements}
            raw = json.dumps({"choices":[{"finish_reason":"stop","message":{"content":json.dumps(result)}}]}).encode()
            self.send_response(200);self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
    server = ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread = Thread(target=server.serve_forever,daemon=True);thread.start()
    def close():
        server.shutdown();server.server_close();thread.join()
    runtime.stack.callback(close)
    model.url = f"http://127.0.0.1:{server.server_port}/v1"
    runtime.model = model
    runtime.env["AUTODATA_TEST_OPENAI_URL"] = model.url
    runtime.article_id = runtime.articles[provider]
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE canonical_articles SET target_rewrite_profile_version='full-prose-auto-v1' WHERE canonical_article_id=%s", (runtime.article_id,))
    def ensure():
        return ensure_article_job(runtime.repo,runtime.article_id,normalization_version="ordered-article-v1",rewrite_profile_version="full-prose-auto-v1")
    return ensure


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
@pytest.mark.parametrize("previous", ["legacy", "v1", "v2"])
def test_automatic_missing_table_caption_refresh_preserves_revision_pair(runtime, monkeypatch, provider, previous):
    from hashlib import sha256
    import json
    from autodata_ingestion import source_article_capture
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.article_lifecycle_store import load_source_revision
    from autodata_ingestion.article_lifecycle_types import (
        MISSING_TABLE_IMAGE_CAPTION_LAYOUT,
        MISSING_TABLE_IMAGE_CAPTION_LAYOUT_V2,
        MISSING_TABLE_IMAGE_CAPTION_LAYOUT_V3,
    )

    chart_ref = "chart/pressure"
    pressure = "Read pressure above 2,000 rpm."
    outlet = "Apply the outlet correction at altitude."
    supply = "Check the supply illustration."
    supply_ref = "chart/supply"
    references = [(chart_ref, pressure), (chart_ref, outlet)]
    prior_captions = [pressure]
    authored_captions = [pressure, outlet]
    if previous in {"v1", "v2"}:
        references = [(supply_ref, supply), (chart_ref, pressure), (supply_ref, supply), (chart_ref, outlet)]
        prior_captions = [supply, pressure, supply, outlet]
        authored_captions = [supply, pressure, outlet]
    rows = [["500 kPa"]]
    if previous == "v2":
        alignment_ref = "chart/alignment"
        alignment = "Align the gauge with the reference mark."
        rows = [[{"text": "500 kPa", "images": [
            {"kind": "image", "asset_resource_ref": alignment_ref, "caption": alignment},
        ]}]]
        references.append((alignment_ref, alignment))
        prior_captions = [alignment, *authored_captions, alignment]
        authored_captions = [alignment, *authored_captions]
    article = {"blocks": [
        {"type": "paragraph", "text": "Remove the pump."},
        {"type": "table", "columns": ["Pressure"], "rows": rows, "images": [
            {"kind": "image", "asset_resource_ref": ref, "caption": caption}
            for ref, caption in references
        ]},
    ]}
    payload, media = article, "application/json"
    if provider == "banktwo":
        payload, media = {"_embedded": {"data": {"article": article}}}, "application/hal+json"
    raw = json.dumps(payload).encode()
    asset_refs = list(dict.fromkeys(ref for ref, _ in references))
    runtime.servers[provider].body(raw, media, assets=asset_refs)
    ensure = automatic_runtime(runtime, provider)
    model = runtime.terra_client()

    def work(job_id, *, hooks=None):
        assert run_article_worker_once(
            runtime.repo, worker_id=uuid4(), registry=runtime.registry, object_store=runtime.objects,
            model_client=model, job_id=job_id, hooks=hooks,
        )

    def revision(revision_id):
        with runtime.repo.connect() as conn:
            return conn.execute(
                """SELECT * FROM canonical_article_revisions
                   WHERE canonical_article_id=%s AND canonical_article_revision_id=%s""",
                (runtime.article_id, revision_id),
            ).fetchone()

    def figures(document):
        [table] = [block for block in document["blocks"] if block["type"] == "table"]
        cell = table["rows"][0][0]
        return [*(cell["images"] if isinstance(cell, dict) else []), *table["images"]]

    retain_captions = source_article_capture._retain_missing_table_captions

    def published_caption_layout(table, missing_refs, first_ids):
        if previous == "legacy":
            return set(), False
        # PR #483 applied the special layout only to resources with distinct captions.
        return retain_captions(table, {key: ref for key, ref in missing_refs.items() if ref == chart_ref}, first_ids)

    # Capture the same raw body and missing assets with the historical behavior.
    with monkeypatch.context() as legacy:
        if previous == "v2":
            legacy.setattr(source_article_capture, "_drop_duplicate_missing_table_summaries", lambda *_: False)
        else:
            legacy.setattr(source_article_capture, "_retain_missing_table_captions", published_caption_layout)
        work(ensure().job_id)
    prior = runtime.read_current()
    assert prior["content_origin"] == "canonical", runtime.diagnostics()
    prior_source_id, prior_canonical_id = prior["source_revision_id"], prior["canonical_revision_id"]
    prior_source = load_source_revision(runtime.repo, prior_source_id)
    prior_canonical = revision(prior_canonical_id)
    marker = "missing_table_image_caption_layout"
    missing = [{"role": "asset", "opaque_ref": ref, "failure_code": "SOURCE_NOT_FOUND"} for ref in asset_refs]
    previous_layout, next_layout = {
        "legacy": (None, MISSING_TABLE_IMAGE_CAPTION_LAYOUT),
        "v1": (MISSING_TABLE_IMAGE_CAPTION_LAYOUT, MISSING_TABLE_IMAGE_CAPTION_LAYOUT_V2),
        "v2": (MISSING_TABLE_IMAGE_CAPTION_LAYOUT_V2, MISSING_TABLE_IMAGE_CAPTION_LAYOUT_V3),
    }[previous]
    active_counts = {"source": 1, "asset": len(asset_refs), "model": 1, "schedule": 1}
    assert prior_canonical["source_revision_id"] == prior_source_id
    assert prior_source.resource_manifest[1:] == missing
    assert prior_source.resource_manifest[0].get(marker) == previous_layout
    historical_figures = figures(prior_source.source_document)
    assert [image["caption"] for image in historical_figures] == prior_captions
    if previous == "v2":
        assert historical_figures[0]["image_id"] != historical_figures[-1]["image_id"]
    assert figures(prior["document"]) == historical_figures
    assert prior["source_content_sha256"] == sha256(raw).hexdigest()
    assert runtime.counters() == active_counts

    def assert_prior_revision():
        assert load_source_revision(runtime.repo, prior_source_id) == prior_source
        assert revision(prior_canonical_id) == prior_canonical

    runtime.reset_counters()
    refreshed_source = None

    def inspect_committed_source(point):
        nonlocal refreshed_source
        if point != "after_source_commit":
            return
        source_view = runtime.read_current()
        assert source_view["availability"] == "available" and source_view["content_origin"] == "source"
        assert source_view["canonical_revision_id"] is None and runtime.model.calls == 0
        assert source_view["source_revision_id"] != prior_source_id
        refreshed_source = load_source_revision(runtime.repo, source_view["source_revision_id"])
        assert source_view["document"] == refreshed_source.source_document
        assert source_view["body"] == refreshed_source.source_body
        assert source_view["steps"] == refreshed_source.source_steps
        assert source_view["images"] == refreshed_source.source_images
        assert refreshed_source.projection_status == "partial"
        assert refreshed_source.body_source_snapshot_id == prior_source.body_source_snapshot_id
        assert refreshed_source.source_fingerprint != prior_source.source_fingerprint
        assert refreshed_source.resource_manifest == [
            {**prior_source.resource_manifest[0], marker: next_layout}, *missing,
        ]
        figures_in_table = figures(source_view["document"])
        assert [image["caption"] for image in figures_in_table] == authored_captions
        assert len({image["image_id"] for image in figures_in_table}) == len(asset_refs)
        assert all(image["unavailable_reason"] == "SOURCE_NOT_FOUND" for image in figures_in_table)
        if previous == "v2":
            assert figures_in_table == historical_figures[:-1]
        assert_prior_revision()

    refresh = runtime.refresh(reason="capture authored missing chart captions")
    work(refresh.job_id, hooks=inspect_committed_source)
    assert refreshed_source is not None
    current = runtime.read_current()
    current_canonical_id = current["canonical_revision_id"]
    assert current["content_origin"] == "canonical", runtime.diagnostics()
    assert current_canonical_id != prior_canonical_id
    assert current["source_revision_id"] == refreshed_source.source_revision_id
    assert revision(current_canonical_id)["source_revision_id"] == refreshed_source.source_revision_id
    assert "Take off the pump." in current["body"]
    assert figures(current["document"]) == figures(refreshed_source.source_document)
    assert runtime.counters() == active_counts
    assert_prior_revision()

    runtime.reset_counters()
    inspection = runtime.refresh(reason="inspect identical structured article bytes")
    work(inspection.job_id)
    reused = runtime.read_current()
    assert reused["processing_state"] == "completed"
    assert reused["source_revision_id"] == refreshed_source.source_revision_id
    assert reused["canonical_revision_id"] == current_canonical_id
    assert reused["document"] == current["document"]
    assert runtime.counters() == {**active_counts, "model": 0}
    assert_prior_revision()

    with runtime.repo.connect() as conn:
        events = conn.execute(
            "SELECT canonical_article_revision_id FROM publication_events WHERE canonical_article_id=%s",
            (runtime.article_id,),
        ).fetchall()
        assert {row["canonical_article_revision_id"] for row in events} == {prior_canonical_id, current_canonical_id}


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
def test_automatic_real_runtime_source_first_publication_and_zero_call_restart(runtime, provider):
    ensure = automatic_runtime(runtime,provider)
    jobs = [ensure().job_id for _ in range(20)]
    assert len(set(jobs)) == 1
    runtime.pause("after_source_commit");runtime.start_workers(2);runtime.await_barrier()
    assert runtime.read_current()["content_origin"] == "source" and runtime.model.calls == 0
    runtime.release("after_source_commit");revision = runtime.await_publication();runtime.stop_workers()
    assert runtime.read_current()["review_status"] == "UNREVIEWED"
    assert runtime.counters() == {"source":1,"asset":0,"model":1,"schedule":1}
    assert runtime.servers["banktwo" if provider == "bankone" else "bankone"].calls == []
    runtime.restart_workers();runtime.reset_counters()
    for _ in range(100):
        assert runtime.read_current()["canonical_revision_id"] == revision
        assert ensure().job_id == jobs[0]
    assert runtime.counters() == {"source":0,"asset":0,"model":0,"schedule":0}
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_reviews").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 1


@pytest.mark.parametrize("point", ["after_model_result_commit", "inside_publication"])
@pytest.mark.parametrize(
    "prompt_version",
    ["v1", "v2", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v12", "v13", "v14", "v15", "v16", "v17", "v18",
     "v19", "v20", "v21", "v22", "v23", "v24", "v25", "v26", "v27", "v28", "v29", "v30", "v31", "v32", "v33", "v34", "v35", "v36", "v37", "v38", "v39", "v40", "v41", "v42", "v43", "v44", "v45", "v46", "v47", "v48", "v49", "v50", "v51", "v52", "v53", "v54", "v55"],
)
def test_automatic_real_process_death_reuses_saved_response(runtime, point, prompt_version):
    replay_saved_response(runtime, point, prompt_version)


@pytest.mark.parametrize("point", ["after_model_result_commit", "inside_publication"])
def test_v10_replay_holds_unchanged_nested_instruction(runtime, point):
    replay_saved_response(runtime, point, "v10", nested_instruction=True)


def replay_saved_response(runtime, point, prompt_version, *, nested_instruction=False):
    ensure = automatic_runtime(runtime, "bankone")
    if prompt_version == "v10":
        # The historical reply omitted all nested slots. An exact torque label
        # may be retained, but unchanged service prose must still stop publication.
        nested = "Remove the seal." if nested_instruction else "Bolt torque: 25 Nm."
        if not nested_instruction:
            runtime.model.mode = "explicit_specification"
            runtime.model.explicit_specification = (nested, None)
        runtime.change_fixture_body(
            (f"<p>Remove the pump.</p><table><tr><td><p>{nested}</p>"
             "<table><tr><td>47 Nm</td></tr></table></td></tr></table>").encode()
        )
    ensure();runtime.pause(point);runtime.start_workers(1);runtime.await_barrier()
    job = runtime.current_job_id();runtime.kill_worker();runtime.expire_lease(job)
    if prompt_version != "v55":
        from hashlib import sha256
        from psycopg.types.json import Jsonb
        from autodata_ingestion.article_lifecycle_types import digest_json
        from autodata_ingestion.procedure_rewrite_auto import (
            _build_auto_prompt_v1, _build_auto_prompt_v2, _build_auto_prompt_v4,
            _build_auto_prompt_v5, _build_auto_prompt_v6, _build_auto_prompt_v7, _build_auto_prompt_v8,
            _build_auto_prompt_v9, _build_auto_prompt_v10, _build_auto_prompt_v12, _build_auto_prompt_v13,
            _build_auto_prompt_v14, _build_auto_prompt_v15, _build_auto_prompt_v16, _build_auto_prompt_v17,
            _build_auto_prompt_v18, _build_auto_prompt_v19, _build_auto_prompt_v20, _build_auto_prompt_v21,
            _build_auto_prompt_v22, _build_auto_prompt_v23, _build_auto_prompt_v24, _build_auto_prompt_v25,
            _build_auto_prompt_v26, _build_auto_prompt_v27, _build_auto_prompt_v28, _build_auto_prompt_v29,
            _build_auto_prompt_v30, _build_auto_prompt_v31, _build_auto_prompt_v32, _build_auto_prompt_v33,
            _build_auto_prompt_v34, _build_auto_prompt_v35, _build_auto_prompt_v36, _build_auto_prompt_v37,
            _build_auto_prompt_v38, _build_auto_prompt_v39, _build_auto_prompt_v40, _build_auto_prompt_v41,
            _build_auto_prompt_v42, _build_auto_prompt_v43, _build_auto_prompt_v44, _build_auto_prompt_v45,
            _build_auto_prompt_v46, _build_auto_prompt_v47, _build_auto_prompt_v48, _build_auto_prompt_v49,
            _build_auto_prompt_v50, _build_auto_prompt_v51, _build_auto_prompt_v52,
            _build_auto_prompt_v53, _build_auto_prompt_v54, validate_auto,
        )
        build_prompt = {
            "v1": _build_auto_prompt_v1,
            "v2": _build_auto_prompt_v2,
            "v4": _build_auto_prompt_v4,
            "v5": _build_auto_prompt_v5,
            "v6": _build_auto_prompt_v6,
            "v7": _build_auto_prompt_v7,
            "v8": _build_auto_prompt_v8,
            "v9": _build_auto_prompt_v9,
            "v10": _build_auto_prompt_v10,
            "v12": _build_auto_prompt_v12,
            "v13": _build_auto_prompt_v13,
            "v14": _build_auto_prompt_v14,
            "v15": _build_auto_prompt_v15,
            "v16": _build_auto_prompt_v16,
            "v17": _build_auto_prompt_v17,
            "v18": _build_auto_prompt_v18,
            "v19": _build_auto_prompt_v19,
            "v20": _build_auto_prompt_v20,
            "v21": _build_auto_prompt_v21,
            "v22": _build_auto_prompt_v22,
            "v23": _build_auto_prompt_v23,
            "v24": _build_auto_prompt_v24,
            "v25": _build_auto_prompt_v25,
            "v26": _build_auto_prompt_v26,
            "v27": _build_auto_prompt_v27,
            "v28": _build_auto_prompt_v28,
            "v29": _build_auto_prompt_v29,
            "v30": _build_auto_prompt_v30,
            "v31": _build_auto_prompt_v31,
            "v32": _build_auto_prompt_v32,
            "v33": _build_auto_prompt_v33,
            "v34": _build_auto_prompt_v34,
            "v35": _build_auto_prompt_v35,
            "v36": _build_auto_prompt_v36,
            "v37": _build_auto_prompt_v37,
            "v38": _build_auto_prompt_v38,
            "v39": _build_auto_prompt_v39,
            "v40": _build_auto_prompt_v40,
            "v41": _build_auto_prompt_v41,
            "v42": _build_auto_prompt_v42,
            "v43": _build_auto_prompt_v43,
            "v44": _build_auto_prompt_v44,
            "v45": _build_auto_prompt_v45,
            "v46": _build_auto_prompt_v46,
            "v47": _build_auto_prompt_v47,
            "v48": _build_auto_prompt_v48,
            "v49": _build_auto_prompt_v49,
            "v50": _build_auto_prompt_v50,
            "v51": _build_auto_prompt_v51,
            "v52": _build_auto_prompt_v52,
            "v53": _build_auto_prompt_v53,
            "v54": _build_auto_prompt_v54,
        }[prompt_version]
        with runtime.repo.connect() as conn:
            candidate = conn.execute("SELECT r.* FROM canonical_article_revisions r JOIN source_fetch_jobs j USING(transformation_key) WHERE j.source_fetch_job_id=%s", (job,)).fetchone()
            context = conn.execute("SELECT captured_context FROM canonical_article_source_observations WHERE source_revision_id=%s ORDER BY captured_at LIMIT 1", (candidate["source_revision_id"],)).fetchone()["captured_context"]
            legacy_prompt = build_prompt(candidate["normalized_source_document"], context=context["vehicle"])
            legacy_hash = sha256(legacy_prompt.encode()).hexdigest()
            response = conn.execute("""UPDATE canonical_article_rewrite_attempts SET prompt_hash=%s
                WHERE canonical_article_revision_id=%s RETURNING response""",
                (legacy_hash, candidate["canonical_article_revision_id"])).fetchone()["response"]
            conn.execute("UPDATE canonical_article_revisions SET model_metadata=%s WHERE canonical_article_revision_id=%s",
                (Jsonb({**candidate["model_metadata"], "prompt_hash": legacy_hash}), candidate["canonical_article_revision_id"]))
            if prompt_version == "v10":
                import json
                from autodata_ingestion.article_document import project_ordered_document
                from autodata_ingestion.procedure_rewrite_auto import render_auto

                source = candidate["normalized_source_document"]
                [original_table] = [block for block in source["blocks"] if block["type"] == "table"]
                assert original_table["rows"][0][0]["blocks"][0]["text"] == nested
                [legacy_slot] = json.loads(legacy_prompt)["slots"]
                assert legacy_slot["path"] == "/blocks/0/text"
                assert any("/rows/" in item["path"] for item in response["replacements"])
                response["replacements"] = [item for item in response["replacements"] if item["path"] == legacy_slot["path"]]
                draft = render_auto(source, response, prompt_version="full-prose-auto-prompt-v10")
                projection = project_ordered_document(draft)
                assert validate_auto(source, draft, response=response, prompt_version="full-prose-auto-prompt-v10").passed
                assert not validate_auto(source, draft, response=response).passed
                conn.execute("""UPDATE canonical_article_revisions SET canonical_document=%s,canonical_body=%s,
                    canonical_steps=%s,canonical_images=%s,rewrite_result_hash=%s WHERE canonical_article_revision_id=%s""",
                    (Jsonb(draft), projection["body"], Jsonb(projection["steps"]), Jsonb(projection["images"]),
                     digest_json(draft), candidate["canonical_article_revision_id"]))
                conn.execute("""UPDATE canonical_article_rewrite_attempts SET response=%s,response_hash=%s
                    WHERE canonical_article_revision_id=%s""",
                    (Jsonb(response), digest_json(response), candidate["canonical_article_revision_id"]))
                candidate["canonical_document"] = draft
            if point == "inside_publication":
                # The earlier validation commit would also have used the old rules.
                report = validate_auto(
                    candidate["normalized_source_document"], candidate["canonical_document"],
                    response=response, prompt_version=f"full-prose-auto-prompt-{prompt_version}",
                ).report
                validation_hash = digest_json(report)
                conn.execute("""UPDATE canonical_article_revisions SET validation_report=%s, validation_hash=%s
                    WHERE canonical_article_revision_id=%s""",
                    (Jsonb(report), validation_hash, candidate["canonical_article_revision_id"]))
                conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint||%s
                    WHERE source_fetch_job_id=%s""", (Jsonb({"validation_hash": validation_hash}), job))
    runtime.barrier = None
    runtime.start_workers(2)
    if nested_instruction:
        runtime.await_phase("needs_review")
    else:
        runtime.await_publication()
    runtime.stop_workers()
    assert runtime.counters() == {"source":1,"asset":0,"model":1,"schedule":1}
    with runtime.repo.connect() as conn:
        events = conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 1
        if nested_instruction:
            state = runtime.read_current()
            assert state["processing_error_code"] == "REWRITE_WORDING_BELOW_90"
            assert state["canonical_revision_id"] is None and state["content_origin"] == "source"
            assert events == 0
            return
        assert events == 1
        if prompt_version == "v10":
            published = conn.execute("""SELECT canonical_document FROM canonical_article_revisions
                WHERE canonical_article_revision_id=%s AND status='published'""",
                (candidate["canonical_article_revision_id"],)).fetchone()["canonical_document"]
            assert published == draft
            [published_table] = [block for block in published["blocks"] if block["type"] == "table"]
            assert published_table["rows"] == original_table["rows"]


# The historical drafts need validation evidence before the publication gate
# checks wording. A held draft never reaches the publication transaction hook.
@pytest.mark.parametrize("point", ["after_model_result_commit", "before_publication"])
@pytest.mark.parametrize("version,original,faithful,mutation,error_code", [
    pytest.param(
        "v54", "Fill the fluid reservoir with at least 1.5 l of brake fluid.", None,
        "Fill the fluid reservoir using at most 1.5 l of brake fluid.", "REWRITE_SPEC_SCOPE_MUTATION",
        id="litre-v54",
    ),
    pytest.param(
        "v53", "Disconnect the fuel line after the gauge returns to zero.",
        "Once the gauge returns to zero, detach the fuel line.",
        "Detach the fuel line before the gauge returns to zero.", "REWRITE_QUALIFIER_MUTATION",
        id="fuel-v53",
    ),
])
def test_automatic_real_process_death_rejects_historical_unsafe_draft(
    runtime, point, version, original, faithful, mutation, error_code,
):
    from hashlib import sha256
    import json
    from psycopg.types.json import Jsonb
    from autodata_ingestion.article_document import project_ordered_document
    from autodata_ingestion.article_lifecycle_types import digest_json
    from autodata_ingestion.procedure_rewrite_auto import (
        _auto_prompt_version, _build_auto_prompt_v53, _build_auto_prompt_v54, render_auto, validate_auto,
    )

    ensure = automatic_runtime(runtime, "bankone", introduction="This procedure describes component access.")
    if faithful is None:
        runtime.change_fixture_body(f"<p>Remove the pump.</p><p>{original}</p>".encode())
        runtime.model.mode = "explicit_specification"
        runtime.model.explicit_specification = (original, None)
    else:
        runtime.change_fixture_body(f"<p>{original}</p>".encode())
        runtime.model.mode = "explicit_rewrite"
        runtime.model.explicit_rewrite = (original, faithful)
    ensure()
    runtime.pause(point)
    runtime.start_workers(1)
    runtime.await_barrier()
    job_id = runtime.current_job_id()
    runtime.kill_worker()
    runtime.expire_lease(job_id)

    # A current worker creates the real process-death checkpoint and source
    # evidence. Replace only draft fields with their historical equivalents.
    validated = point == "before_publication"
    prompt_version = f"full-prose-auto-prompt-{version}"
    build_historical_prompt = {"v53": _build_auto_prompt_v53, "v54": _build_auto_prompt_v54}[version]
    with runtime.repo.connect() as conn:
        candidate = conn.execute("""SELECT r.* FROM canonical_article_revisions r
            JOIN source_fetch_jobs j USING(transformation_key) WHERE j.source_fetch_job_id=%s""", (job_id,)).fetchone()
        revision_id = candidate["canonical_article_revision_id"]
        source_id = candidate["source_revision_id"]
        assert candidate["status"] == ("validated" if validated else "building")
        assert candidate["published_at"] is None
        source = candidate["normalized_source_document"]
        observation = conn.execute("""SELECT * FROM canonical_article_source_observations
            WHERE source_revision_id=%s ORDER BY captured_at LIMIT 1""", (source_id,)).fetchone()
        vehicle = observation["captured_context"]["vehicle"]
        prompt = build_historical_prompt(source, context=vehicle)
        prompt_hash = sha256(prompt.encode()).hexdigest()
        assert _auto_prompt_version(source, context=vehicle, prompt_hash=prompt_hash) == prompt_version
        attempt = conn.execute("""SELECT * FROM canonical_article_rewrite_attempts
            WHERE canonical_article_revision_id=%s""", (revision_id,)).fetchone()
        assert attempt["status"] == "succeeded"
        response = deepcopy(attempt["response"])
        slots = json.loads(prompt)["slots"]
        assert [slot["path"] for slot in slots] == [item["path"] for item in response["replacements"]]
        [target] = [slot for slot in slots if slot["text"] == original]
        assert target["required_action"] == "rewrite"
        [replaced] = [item for item in response["replacements"] if item["path"] == target["path"]]
        replaced.update(action="rewrite", text=mutation, reason="")
        draft = render_auto(source, response, prompt_version=prompt_version)
        historical = validate_auto(source, draft, response=response, prompt_version=prompt_version)
        assert historical.passed
        assert validate_auto(source, draft, response=response).error_codes == (error_code,)
        projection = project_ordered_document(draft)
        report = historical.report if validated else {}
        report_hash = digest_json(report)
        conn.execute("""UPDATE canonical_article_rewrite_attempts SET prompt_hash=%s,response=%s,response_hash=%s
            WHERE rewrite_attempt_id=%s""", (prompt_hash, Jsonb(response), digest_json(response), attempt["rewrite_attempt_id"]))
        conn.execute("""UPDATE canonical_article_revisions SET canonical_document=%s,canonical_body=%s,
            canonical_steps=%s,canonical_images=%s,rewrite_result_hash=%s,model_metadata=%s,
            validation_report=%s,validation_hash=%s WHERE canonical_article_revision_id=%s""",
            (Jsonb(draft), projection["body"], Jsonb(projection["steps"]), Jsonb(projection["images"]), digest_json(draft),
             Jsonb({**candidate["model_metadata"], "prompt_hash": prompt_hash}), Jsonb(report), report_hash, revision_id))
        if validated:
            conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint||%s
                WHERE source_fetch_job_id=%s""", (Jsonb({"validation_hash": report_hash}), job_id))
        source_revision = conn.execute("SELECT * FROM canonical_article_source_revisions WHERE source_revision_id=%s",
                                       (source_id,)).fetchone()

    before = recovery_snapshot(runtime.repo)
    assert before["publication_events"] == []
    assert runtime.read_current()["content_origin"] == "source"
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}
    runtime.barrier = None
    runtime.start_workers(2)
    runtime.wait_for(lambda: runtime.read_current()["processing_state"] in ("completed", "failed", "needs_review"))
    runtime.stop_workers()

    state = runtime.read_current()
    assert state["processing_error_code"] == error_code, state["processing_state"]
    assert state["processing_state"] in ("failed", "needs_review")
    assert state["content_origin"] == "source"
    assert state["source_revision_id"] == source_id
    assert state["canonical_revision_id"] is None
    assert original in state["body"] and mutation not in state["body"]
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}
    after = recovery_snapshot(runtime.repo)
    assert after["publication_events"] == after["canonical_article_reviews"] == []
    assert after["canonical_article_rewrite_attempts"] == before["canonical_article_rewrite_attempts"]
    [saved_before] = before["canonical_article_revisions"]
    [saved_after] = after["canonical_article_revisions"]
    expected_report_hash = digest_json(historical.report)
    # A building draft still records its historical validation before the
    # publication gate runs. A validated draft already has that exact report.
    assert saved_after == {
        **saved_before,
        "status": "validated",
        "validation_report": historical.report,
        "validation_hash": expected_report_hash,
    }
    [job] = [row for row in after["source_fetch_jobs"] if row["source_fetch_job_id"] == job_id]
    assert job["status"] == "dead_letter" and job["retryable"] is False
    assert job["checkpoint"]["normalized_document"] == source
    assert job["checkpoint"]["validation_hash"] == expected_report_hash
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT * FROM canonical_article_source_revisions WHERE source_revision_id=%s",
                            (source_id,)).fetchone() == source_revision
        assert conn.execute("""SELECT * FROM canonical_article_source_observations
            WHERE source_revision_id=%s ORDER BY captured_at LIMIT 1""", (source_id,)).fetchone() == observation


@pytest.mark.parametrize("mode,source_html,expected_text,expected_code", [
    ("copy", b"<ol><li>Remove the pump.</li></ol>", "Remove the pump.", "REWRITE_PROSE_TOO_SIMILAR"),
    (
        "unsafe", b"<p>Never connect the battery while the connector is wet.</p>",
        "Never connect the battery while the connector is wet.", "REWRITE_SAFETY_MUTATION",
    ),
])
def test_automatic_rejected_rewrite_leaves_source_readable(runtime, mode, source_html, expected_text, expected_code):
    ensure = automatic_runtime(runtime, "bankone")
    runtime.change_fixture_body(source_html)
    runtime.model.mode = mode
    job = ensure().job_id
    runtime.start_workers(1)
    runtime.wait_for(lambda: runtime.read_current()["processing_error_code"] == expected_code)
    runtime.stop_workers()

    state = runtime.read_current()
    assert state["content_origin"] == "source"
    assert state["canonical_revision_id"] is None
    assert expected_text in state["body"]
    with runtime.repo.connect() as conn:
        attempt = conn.execute(
            "SELECT status, error_code FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s", (job,),
        ).fetchone()
        assert attempt == {"status": "failed", "error_code": expected_code}
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 0
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}


def _fixture_wording_overlaps(original, draft):
    # These single-instruction fixtures each contain at least three ordinary
    # words and no repeated trigrams. Count their shared phrases independently.
    import re
    from autodata_ingestion.procedure_rewrite_full import _TOKENS

    def phrases(text):
        words = re.findall(r"\w+", _TOKENS.sub(" ", text).casefold())
        triples = set(zip(words, words[1:], words[2:]))
        assert len(triples) == len(words) - 2 > 0
        return triples

    source, candidate = phrases(original), phrases(draft)
    return 10 * len(source & candidate) > min(len(source), len(candidate))


def _held_candidate_body(runtime, job, state, *, field):
    assert state["processing_state"] == "needs_review"
    assert state["processing_error_code"] == "REWRITE_WORDING_BELOW_90"
    assert state["canonical_revision_id"] is None and state["content_origin"] == "source"
    with runtime.repo.connect() as conn:
        candidate = conn.execute("""
            SELECT r.status, r.canonical_body, r.published_at, r.canonical_article_revision_id,
                   j.checkpoint->'workshop_quality' AS quality
            FROM source_fetch_jobs j
            JOIN canonical_article_revisions r ON r.transformation_key=j.transformation_key
            WHERE j.source_fetch_job_id=%s AND j.status='needs_review' AND NOT j.retryable
              AND r.source_revision_id=j.source_revision_id
              AND r.canonical_article_revision_id::text=j.checkpoint->>'candidate_revision_id'
        """, (job,)).fetchone()
    assert candidate["status"] == "validated" and candidate["published_at"] is None
    quality = candidate["quality"]
    assert quality["revision_id"] == str(candidate["canonical_article_revision_id"])
    # A fresh summary can lift the total to 90% while an individual step fails.
    assert quality["below_minimum"] and field in quality["fields_below_minimum"]
    assert 0 <= quality["new_phrases"] < quality["phrases"]
    return candidate["canonical_body"]


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
@pytest.mark.parametrize("original,draft,error_code,include_warning", [
    pytest.param(
        "Apply silicone grease to the caliper pins.",
        "Lubricate caliper pins with silicone grease.", None, False, id="without-warning",
    ),
    pytest.param(
        "Apply silicone grease to the caliper pins.",
        "Lubricate caliper pins with silicone grease.", None, True, id="distinct",
    ),
    pytest.param(
        "Apply silicone grease to the caliper slide pins.",
        "Lubricate the caliper slide pins with silicone grease.", None, True, id="faithful",
    ),
    pytest.param(
        "Apply silicone grease to the caliper slide pins.",
        "Lubricate the caliper slide pins with copper grease.", "REWRITE_LUBRICATION_MUTATION", True, id="material",
    ),
    pytest.param(
        "Apply silicone grease to the caliper slide pins.",
        "Lubricate the brake pad friction surfaces with silicone grease.", "REWRITE_LUBRICATION_MUTATION", True, id="recipient",
    ),
])
def test_automatic_lubrication_assignment(runtime, provider, original, draft, error_code, include_warning):
    import json

    warning = "Never put lubricant on the brake pad friction surfaces."
    lines = (original, warning) if include_warning else (original,)
    introduction = "This procedure describes caliper servicing."
    ensure = automatic_runtime(runtime, provider, introduction=introduction)
    if provider == "bankone":
        payload = {"blocks": [{"type": "paragraph", "text": text} for text in lines]}
        media_type = "application/json"
    else:
        payload = {"_embedded": {"data": {"article": {"content": "".join(f"<p>{text}</p>" for text in lines)}}}}
        media_type = "application/hal+json"
    runtime.servers[provider].body(json.dumps(payload).encode(), media_type)
    runtime.model.mode = "explicit_rewrite"
    runtime.model.explicit_rewrite = original, draft
    runtime.model.retained_texts = lines[1:]
    job = ensure().job_id
    runtime.start_workers(1)
    runtime.wait_for(lambda: runtime.read_current()["processing_state"] in ("completed", "failed", "needs_review"))
    runtime.stop_workers()

    state = runtime.read_current()
    with runtime.repo.connect() as conn:
        attempt = conn.execute(
            "SELECT status, error_code FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s", (job,),
        ).fetchone()
        events = conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]
    if error_code is None and include_warning:
        # The warning is scored independently even when every phrase of the
        # instruction changed. A candidate must pass both fields to publish.
        body = _held_candidate_body(runtime, job, state, field="system_theory/0/points/1")
        assert body.splitlines() == [introduction, draft, warning]
        assert state["body"].splitlines() == [original, warning]
        assert attempt == {"status": "succeeded", "error_code": None}
        assert events == 0
    elif error_code is None:
        assert state["content_origin"] == "canonical"
        assert state["body"].splitlines() == [introduction, draft]
        assert attempt == {"status": "succeeded", "error_code": None}
        assert events == 1
    else:
        assert state["content_origin"] == "source"
        assert state["canonical_revision_id"] is None
        assert state["body"].splitlines() == [original, warning]
        assert attempt == {"status": "failed", "error_code": error_code}
        assert events == 0
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
@pytest.mark.parametrize("preserved", [True, False])
@pytest.mark.parametrize(("original", "valid", "invalid", "error_code"), [
    pytest.param(
        "Remove the pump while the ignition is off.",
        "With the ignition off, take the pump off.",
        "With the ignition on, take the pump off.", "REWRITE_QUALIFIER_MUTATION", id="ignition",
    ),
    pytest.param(
        "Inspect connector C-17 for corrosion.",
        "Check the C-17 connector for signs of corrosion.",
        "Check the C-17 connector for signs of wear.", "REWRITE_QUALIFIER_MUTATION", id="inspection",
    ),
    pytest.param(
        "Inspect connector C-17 for corrosion and cracks.",
        "Check the C-17 connector for signs of cracking and corrosion.",
        "Check the C-17 connector for signs of corrosion.", "REWRITE_QUALIFIER_MUTATION", id="compound-inspection",
    ),
    pytest.param(
        "Either disconnect the battery cable or disconnect the service plug.",
        "Detach either the service plug or the battery cable.",
        "Detach either the battery cable or the pump connector.", "REWRITE_CLAUSE_MUTATION", id="alternatives",
    ),
    pytest.param(
        "Disconnect the battery cable before removing the fuse.",
        "Take the fuse off after detaching the battery cable.",
        "Detach the battery cable and take the fuse off.", "REWRITE_CLAUSE_MUTATION", id="temporal-order",
    ),
    pytest.param(
        "Remove the inlet cover, then remove the cable shield.",
        "Take the cable shield off after lifting off the inlet cover.",
        "Take the inlet cover off.", "REWRITE_CLAUSE_MUTATION", id="ordered-omission",
    ),
    pytest.param(
        "Install the seal while the ignition is off and the flange is dry.",
        "With the flange dry and the ignition switched off, fit the seal into place.",
        "With the ignition on and the flange wet, fit the seal into place.",
        "REWRITE_QUALIFIER_MUTATION", id="conjunctive-simultaneous",
    ),
    pytest.param(
        "Open the line while the brake system is depressurized.",
        "With the brake system depressurised, open the line.",
        "With the brake system pressurized, open the line.",
        "REWRITE_QUALIFIER_MUTATION", id="pressure-prerequisite",
    ),
    pytest.param(
        "Depressurize the brake system before opening the line.",
        "Open the line after relieving pressure in the brake system.",
        "Open the line before releasing pressure from the brake system.",
        "REWRITE_CLAUSE_MUTATION", id="pressure-release-order",
    ),
    pytest.param(
        "Disconnect negative battery terminal.",
        "Detach the minus terminal from the battery.",
        "Detach the positive battery terminal.",
        "REWRITE_QUALIFIER_MUTATION", id="battery-terminal-polarity",
    ),
    pytest.param(
        "Raise and support the vehicle.",
        "Lift the vehicle, then support it securely.",
        "Lift the vehicle to gain access.",
        "REWRITE_CLAUSE_MUTATION", id="vehicle-lift-support",
    ),
    pytest.param(
        "Bleed the brake system and check for leaks.",
        "Purge air from the brake system, then inspect it for leakage.",
        "Check the brake system for any sign of leakage.",
        "REWRITE_CLAUSE_MUTATION", id="brake-bleed-leak-check",
    ),
    pytest.param(
        "Remove retaining clip. Pull wiring harness plug firmly.",
        "Take the retaining clip off, then give the wiring harness plug a firm pull.",
        "Take the retaining clip off, then pull the wiring harness plug gently.",
        "REWRITE_CLAUSE_MUTATION", id="harness-firm-pull",
    ),
    pytest.param(
        "Inspect the alignment marks before removing the pump.",
        "Check the pump alignment marks before removal.",
        "Check the guide marks before taking the pump off.",
        "REWRITE_CLAUSE_MUTATION", id="alignment-marks-before-removal",
    ),
    pytest.param(
        "Install a new oil seal after the flange is dry.",
        "After the flange has dried, fit the replacement oil seal into place.",
        "After the flange has dried, fit the replacement gasket into place.",
        "REWRITE_QUALIFIER_MUTATION", id="dry-replacement-installation",
    ),
    pytest.param(
        "Drain the pump.",
        "Empty the pump.",
        "Fill the pump with fluid.",
        "REWRITE_ACTION_MUTATION", id="pump-drain",
    ),
    pytest.param(
        "Drain the fixture reservoir.",
        "The fixture reservoir must be drained.",
        "Fill the fixture reservoir.",
        "REWRITE_ACTION_MUTATION", id="fixture-reservoir-fidelity",
    ),
    pytest.param(
        "Remove the damaged line and clean the fittings before installation.",
        "Take the damaged line off. Before installation, clean the fittings.",
        "Take the damaged line off before installation.",
        "REWRITE_CLAUSE_MUTATION", id="line-fitting-cleaning",
    ),
    pytest.param(
        "Visually inspect brake lines and replace as required.",
        "Check the brake lines visually and replace them as needed.",
        "Check the brake lines visually and replace them.",
        "REWRITE_QUALIFIER_MUTATION", id="brake-line-conditional-replacement",
    ),
    pytest.param(
        "Tighten the cover bolts by hand.",
        "Hand-tighten the cover bolts.",
        "Use an impact wrench to tighten the cover bolts.",
        "REWRITE_QUALIFIER_MUTATION", id="hand-tightening-method",
    ),
    pytest.param(
        "Tighten the cover bolts in a crisscross pattern.",
        "Tighten the cover bolts in an alternating diagonal sequence.",
        "Tighten the cover bolts in clockwise order.",
        "REWRITE_QUALIFIER_MUTATION", id="crisscross-tightening-order",
    ),
    pytest.param(
        "Tighten the cover bolts by hand in a crisscross pattern.",
        "Hand-tighten the cover bolts in an alternating diagonal sequence.",
        "Use an impact wrench to tighten the cover bolts in a crisscross pattern.",
        "REWRITE_QUALIFIER_MUTATION", id="compound-fastener-tightening",
    ),
    pytest.param(
        "Remove the retaining clip and replace terminal C-17 if damaged.",
        "Take the retaining clip off. If terminal C-17 is damaged, replace it.",
        "Take the retaining clip off and replace terminal C-17.",
        "REWRITE_QUALIFIER_MUTATION", id="conditional-terminal-replacement",
    ),
    pytest.param(
        "Wear eye protection before starting the engine.",
        "Before starting the engine, put on eye protection.",
        "After the engine starts, put on eye protection.",
        "REWRITE_QUALIFIER_MUTATION", id="prestart-eye-protection",
    ),
    pytest.param(
        "Pull the wiring harness plug with a maximum force of 35 N.",
        "Use a force of no more than 35 N to pull the wiring harness plug.",
        "Pull the wiring harness plug with a minimum force of 35 N.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="harness-pull-force-limit-maximum",
    ),
    pytest.param(
        "Pull the wiring harness plug with a minimum force of 35 N.",
        "Apply at least 35 N of force when pulling the wiring harness plug.",
        "Pull the wiring harness plug with a maximum force of 35 N.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="harness-pull-force-limit-minimum",
    ),
    pytest.param(
        "Disconnect the battery before service.",
        "Carry out the service after disconnecting the battery.",
        "After servicing, detach the battery.",
        "REWRITE_CLAUSE_MUTATION", id="disconnect-before-service",
    ),
    pytest.param(
        "Remove the oil pan and clean the strainer before releasing the pump body.",
        "Take the oil pan off. Before releasing the pump body, clean the strainer.",
        "Take the oil pan off and clean the strainer after releasing the pump body.",
        "REWRITE_CLAUSE_MUTATION", id="oil-pump-strainer-preparation",
    ),
    pytest.param(
        "Remove the oil pan and clean the strainer before releasing the pump body.",
        "Take the oil pan off, then clean the strainer before releasing the pump body.",
        "Clean the strainer before releasing the pump body, then remove the oil pan.",
        "REWRITE_CLAUSE_MUTATION", id="oil-pump-strainer-preparation-order",
    ),
    pytest.param(
        "Inspect the brake connector before service. Remove the retaining clip and replace the terminal if damaged.",
        "Before servicing, check the brake connector. Take the retaining clip off. If the terminal is damaged, replace it.",
        "Inspect the brake connector before service. Take the retaining clip off. If the terminal is damaged, replace it.",
        "REWRITE_PROSE_TOO_SIMILAR", id="copied-editable-sentence",
    ),
    pytest.param(
        "Inspect the brake connector before service. Remove the retaining clip and replace the terminal if damaged.",
        "Check the brake connector before servicing, then take off the retaining clip and replace the terminal if it shows damage.",
        "Before servicing, check the brake connector. Take the retaining clip off and replace the terminal.",
        "REWRITE_QUALIFIER_MUTATION", id="multi-sentence-terminal-condition",
    ),
    pytest.param(
        "Disconnect the battery, remove the shared drive belt, and inspect the mounting area before replacing both components.",
        "Detach the battery and take off the shared drive belt. Replace both components after checking the mounting area.",
        "Detach the battery, take the shared drive belt off, and check the mounting area after replacing both components.",
        "REWRITE_CLAUSE_MUTATION", id="combined-replacement-preparation",
    ),
    pytest.param(
        "Rotate the adjuster clockwise until the guide slots align.",
        "Bring the guide slots into alignment by turning the adjuster clockwise.",
        "Bring the guide slots into alignment by turning the adjuster counterclockwise.",
        "REWRITE_DIRECTION_MUTATION", id="qualitative-rotation-direction",
    ),
    pytest.param(
        "Open the coolant reservoir when the engine has cooled.",
        "When the engine has cooled, open the coolant reservoir.",
        "Open the coolant reservoir before the engine cools down.",
        "REWRITE_QUALIFIER_MUTATION", id="coolant-prerequisite",
    ),
    pytest.param(
        "Disconnect the battery cable before working on the high-voltage connector.",
        "Before working on the high-voltage connector, detach the battery cable.",
        "Detach the battery cable after carrying out work on the high-voltage connector.",
        "REWRITE_QUALIFIER_MUTATION", id="connector-service-prerequisite",
    ),
    pytest.param(
        "On vehicles with air suspension, remove the shield.",
        "Take the shield off on vehicles equipped with air suspension.",
        "Take the shield off on all vehicles.",
        "REWRITE_QUALIFIER_MUTATION", id="vehicle-option-qualifier",
    ),
    pytest.param(
        "Open the coolant reservoir with the engine cold.",
        "With the engine cold, open the coolant reservoir.",
        "Open the coolant reservoir with the engine at operating temperature.",
        "REWRITE_QUALIFIER_MUTATION", id="coolant-state-qualifier",
    ),
    pytest.param(
        "Vehicles with air suspension: Remove the shield.",
        "Take the shield off on vehicles with air suspension.",
        "Take the shield off.",
        "REWRITE_QUALIFIER_MUTATION", id="vehicle-equipment-heading",
    ),
    pytest.param(
        "Open the coolant reservoir provided the engine is cool.",
        "Provided that the engine is cool, open the coolant reservoir.",
        "Open the coolant reservoir provided that the engine is hot.",
        "REWRITE_QUALIFIER_MUTATION", id="coolant-provided-qualifier",
    ),
    pytest.param(
        "Inspect the radiator cap for leakage above 95 C.",
        "Above 95 C, check the radiator cap for signs of leakage.",
        "Check the radiator cap for signs of leakage below 95 C.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature-celsius-threshold",
    ),
    pytest.param(
        "Check the coolant tank for leakage above 200F.",
        "Above 200F, inspect the coolant tank for signs of leakage.",
        "Inspect the coolant tank for signs of leakage below 200F.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature-fahrenheit-threshold",
    ),
    pytest.param(
        "Release the cap after the engine reaches 90 C.",
        "After the engine reaches 90 C, release the cap.",
        "Release the cap before the engine reaches 90 C.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature-timing",
    ),
    pytest.param(
        "Disconnect the fuel line after the gauge returns to zero.",
        "Once the gauge returns to zero, detach the fuel line.",
        "Detach the fuel line before the gauge returns to zero.",
        "REWRITE_QUALIFIER_MUTATION", id="fuel-line-zero-gauge-prerequisite",
    ),
    pytest.param(
        "Remove the fuel rail after pressure in the rail has dissipated.",
        "After pressure in the rail has dissipated, take off the fuel rail.",
        "Take off the fuel rail before pressure in the rail has dissipated.",
        "REWRITE_QUALIFIER_MUTATION", id="fuel-rail-residual-pressure-prerequisite",
    ),
    pytest.param(
        "Disconnect the fuel line after depressurizing the fuel rail.",
        "After depressurizing the fuel rail, detach the fuel line.",
        "Detach the fuel line before depressurizing the fuel rail.",
        "REWRITE_QUALIFIER_MUTATION", id="fuel-line-depressurization-prerequisite",
    ),
    pytest.param(
        "Disconnect the fuel line after the vehicle is parked.",
        "After the vehicle is parked, detach the fuel line.",
        "Detach the fuel line before the vehicle is parked.",
        "REWRITE_QUALIFIER_MUTATION", id="fuel-line-parked-vehicle-prerequisite",
    ),
])
def test_automatic_qualifier_controls_publication(runtime, provider, preserved, original, valid, invalid, error_code):
    ensure = automatic_runtime(runtime, provider)
    runtime.change_fixture_body(f"<ol><li>{original}</li></ol>".encode())
    runtime.model.mode = "explicit_rewrite"
    runtime.model.explicit_rewrite = (original, valid if preserved else invalid)
    job = ensure().job_id
    runtime.start_workers(1)
    runtime.wait_for(lambda: runtime.read_current()["processing_state"] in ("completed", "failed", "needs_review"))
    runtime.stop_workers()

    state = runtime.read_current()
    with runtime.repo.connect() as conn:
        attempt = conn.execute(
            "SELECT status, error_code FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s", (job,),
        ).fetchone()
        events = conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]
    if preserved and _fixture_wording_overlaps(original, valid):
        assert valid in _held_candidate_body(runtime, job, state, field="service_procedures/0/steps/0/action")
        assert original in state["body"] and invalid not in state["body"]
        assert attempt == {"status": "succeeded", "error_code": None}
        assert events == 0
    elif preserved:
        assert state["content_origin"] == "canonical"
        assert valid in state["body"]
        assert attempt == {"status": "succeeded", "error_code": None}
        assert events == 1
    else:
        assert state["content_origin"] == "source"
        assert state["canonical_revision_id"] is None
        assert original in state["body"]
        assert invalid not in state["body"]
        assert attempt == {"status": "failed", "error_code": error_code}
        assert events == 0
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
@pytest.mark.parametrize("preserved", [True, False])
@pytest.mark.parametrize(("original", "invalid", "expected_code"), [
    pytest.param(
        "Tighten the cover bolts to 18 N-m and the bracket bolts to 25 N-m.",
        "Torque the bracket bolts to 18 N-m and the cover bolts to 25 N-m.", "REWRITE_SPEC_SCOPE_MUTATION", id="torque",
    ),
    pytest.param(
        "Hold the reset button for 5 seconds and the mode button for 10 seconds.",
        "Press and hold the mode button for 5 seconds and the reset button for 10 seconds.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="duration",
    ),
    pytest.param(
        "Apply 5 VDC to the sensor signal pin and 12 VDC to the supply pin.",
        "Feed the supply pin with 5 VDC and the sensor signal pin with 12 VDC.", "REWRITE_SPEC_SCOPE_MUTATION", id="electrical",
    ),
    pytest.param(
        "Set the inlet pressure to 18 PSI and the outlet pressure to 25 PSI.",
        "Adjust the outlet pressure to 18 PSI and the inlet pressure to 25 PSI.", "REWRITE_SPEC_SCOPE_MUTATION", id="pressure",
    ),
    pytest.param(
        "Set the intake sensor to 18 deg C and the outlet sensor to 25 deg C.",
        "Use 18 deg C as the outlet sensor setting and 25 deg C as the intake sensor setting.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature",
    ),
    pytest.param(
        "95 C minimum for the cooling fan test.",
        "For the cooling fan test, use 95 C maximum.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature-postfix-bound",
    ),
    pytest.param(
        "The thermostat test requires a minimum of 95 C.",
        "A maximum of 95 C is specified for the thermostat test.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature-bound-of",
    ),
    pytest.param(
        "The radiator should be checked from 40 C to 60 C.",
        "The radiator needs to be inspected at the endpoints 40 C and 60 C.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature-contextual-range",
    ),
    pytest.param(
        "Tighten the insert before the housing reaches 90 C.",
        "Tighten the insert after the housing reaches 90 C.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="temperature-generic-subject-timing",
    ),
    pytest.param(
        "Fill the fluid reservoir with at least 1.5 l of brake fluid.",
        "Fill the fluid reservoir using at most 1.5 l of brake fluid.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="lowercase-litre-spaced-limit",
    ),
    pytest.param(
        "Fill the fluid reservoir with at least 1.5l of brake fluid.",
        "Fill the fluid reservoir using at most 1.5l of brake fluid.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="lowercase-litre-joined-limit",
    ),
    pytest.param(
        "Oil capacity is 4.2 l maximum.",
        "The minimum oil capacity is 4.2 l.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="lowercase-litre-capacity",
    ),
    pytest.param(
        "Fill the coolant tank with between 1.5 l and 2.0 l of coolant.",
        "Fill the coolant tank at either endpoint, 1.5 l or 2.0 l of coolant.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="lowercase-litre-range",
    ),
    pytest.param(
        "The heater winding resistance is 3 to 5 kOhms and the sensor winding resistance is 8 to 12 kOhms.",
        "Use 3 to 5 kOhms as the sensor winding range and 8 to 12 kOhms as the heater winding range.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="resistance",
    ),
    pytest.param(
        "Keep your hands clear of the moving fan.",
        "Keep your hands close to the moving fan.", "REWRITE_SAFETY_MUTATION", id="clearance-warning",
    ),
    pytest.param(
        "Turn the adjuster 1.5 turns clockwise.",
        "Give the locknut 1.5 turns counterclockwise.", "REWRITE_SPEC_SCOPE_MUTATION", id="rotation",
    ),
    pytest.param(
        "Press the retaining pin with a maximum force of 35 N.",
        "When pressing the retaining pin, apply at least 35 N.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="measured-force-bound",
    ),
    pytest.param(
        "Press the retaining pin with a maximum force of 35 N.",
        "When pressing the guide pin, apply at most 35 N.",
        "REWRITE_SPEC_SCOPE_MUTATION", id="measured-force-recipient",
    ),
    pytest.param(
        "Remove the shield when the vehicle has air suspension.",
        "Take the shield off.",
        "REWRITE_QUALIFIER_MUTATION", id="possession-equipment-qualifier",
    ),
])
def test_automatic_specification_units_control_publication(runtime, provider, preserved, original, invalid, expected_code):
    ensure = automatic_runtime(runtime, provider)
    runtime.change_fixture_body(f"<p>Remove the pump.</p><p>{original}</p>".encode())
    runtime.model.mode = "explicit_specification"
    runtime.model.explicit_specification = (original, None if preserved else invalid)
    job = ensure().job_id
    runtime.start_workers(1)
    runtime.wait_for(lambda: runtime.read_current()["processing_state"] in ("completed", "failed", "needs_review"))
    runtime.stop_workers()

    state = runtime.read_current()
    assert original in state["body"]
    assert invalid not in state["body"]
    with runtime.repo.connect() as conn:
        attempt = conn.execute(
            "SELECT status, error_code FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s", (job,),
        ).fetchone()
        events = conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"]
    if preserved:
        # Keeping a specification intact passes technical validation. A complete
        # instruction containing that specification is still independently scored.
        body = _held_candidate_body(runtime, job, state, field="system_theory/0/points/1")
        assert body.splitlines() == ["This procedure describes removing the pump.", "Take off the pump.", original]
        assert state["body"].splitlines() == ["Remove the pump.", original]
        assert attempt == {"status": "succeeded", "error_code": None}
        assert events == 0
    else:
        assert state["content_origin"] == "source"
        assert state["canonical_revision_id"] is None
        assert attempt == {"status": "failed", "error_code": expected_code}
        assert events == 0
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
def test_automatic_standalone_specification_can_publish_unchanged(runtime, provider):
    ensure = automatic_runtime(runtime, provider)
    specification = "Cover bolts: 18 N-m."
    runtime.change_fixture_body(f"<p>Remove the pump.</p><p>{specification}</p>".encode())
    runtime.model.mode = "explicit_specification"
    runtime.model.explicit_specification = (specification, None)
    ensure()
    runtime.start_workers(1)
    runtime.await_publication()
    runtime.stop_workers()

    state = runtime.read_current()
    assert state["content_origin"] == "canonical"
    assert state["body"].splitlines() == ["This procedure describes removing the pump.", "Take off the pump.", specification]
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 1, "schedule": 1}


@pytest.mark.parametrize("failure,expected_code,expected_stage", [
    ("parse", "REWRITE_RESPONSE_INVALID", "content_json"),
    ("binding", "REWRITE_STORAGE_BINDING_INVALID", "storage_binding"),
    ("projection", "REWRITE_STORAGE_PROJECTION_INVALID", "storage_projection"),
])
def test_rewrite_failure_checkpoint_distinguishes_parser_and_storage(runtime, monkeypatch, failure, expected_code, expected_stage):
    import io
    import json
    from dataclasses import replace
    from autodata_ingestion import article_lifecycle_store as store
    from autodata_ingestion.article_lifecycle import run_article_worker_once

    secret = "SECRET_PROMPT_LICENSED_SOURCE_BODY"
    if failure == "parse":
        def malformed_response(request, timeout):
            choice = {"finish_reason": "stop", "message": {"content": secret}}
            return io.BytesIO(json.dumps({"choices": [choice]}).encode())

        client = runtime.terra_client(transport=malformed_response)
    else:
        client = runtime.terra_client()
        original = store.store_rewrite_result

        def broken_store(repo, lease, result, **kwargs):
            if failure == "binding":
                return original(repo, lease, replace(result, input_hash="0" * 64), **kwargs)
            from autodata_ingestion import article_document
            with monkeypatch.context() as patcher:
                def broken_projection(*args, **kwargs):
                    raise ValueError(secret)
                patcher.setattr(article_document, "project_ordered_document", broken_projection)
                return original(repo, lease, result, **kwargs)
        monkeypatch.setattr(store, "store_rewrite_result", broken_store)
    runtime.ensure()
    assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
        object_store=runtime.objects, model_client=client, job_id=runtime.current_job_id())
    with runtime.repo.connect() as conn:
        job=conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",(runtime.current_job_id(),)).fetchone()
        attempt=conn.execute("SELECT * FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s",(runtime.current_job_id(),)).fetchone()
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_revisions").fetchone()["n"] == 0
    assert job["error_code"] == expected_code
    assert attempt["status"] == "failed" and attempt["response"] is None
    diagnostic=job["checkpoint"]["rewrite_failure"]
    assert diagnostic["diagnostics"]["stage"] == expected_stage
    assert diagnostic["attempt_id"] == str(attempt["rewrite_attempt_id"])
    if failure == "parse":
        assert diagnostic["code"] == "OPENAI_CONTENT_JSON_INVALID"
    assert secret not in json.dumps(diagnostic)
    assert runtime.read_current()["content_origin"] == "source"


@pytest.mark.parametrize("status, body, code", [
    (402, b"", "OPENAI_HTTP_ERROR"),
    (429, b'{"error":{"code":"insufficient_quota"}}', "OPENAI_INSUFFICIENT_QUOTA"),
])
def test_model_payment_refusal_records_a_final_failure_without_retry(runtime, status, body, code):
    from io import BytesIO
    from urllib.error import HTTPError
    from autodata_ingestion.article_lifecycle import run_article_worker_once

    def payment_required(request, timeout):
        raise HTTPError(request.full_url, status, "PRIVATE_PROVIDER_BODY", {}, BytesIO(body))

    ensure = automatic_runtime(runtime, "bankone")
    ensure()
    client = runtime.terra_client(transport=payment_required)
    args = dict(worker_id=uuid4(), registry=runtime.registry, object_store=runtime.objects,
                model_client=client, job_id=runtime.current_job_id())
    assert run_article_worker_once(runtime.repo, **args)
    assert not run_article_worker_once(runtime.repo, **args)
    with runtime.repo.connect() as conn:
        attempt, = conn.execute("SELECT * FROM canonical_article_rewrite_attempts").fetchall()
        job = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (args["job_id"],)).fetchone()
    assert attempt["status"] == "failed" and attempt["dispatched_at"] is not None
    assert attempt["response"] is None and attempt["error_code"] == "MODEL_PAYMENT_REQUIRED"
    assert job["status"] == "dead_letter" and job["error_code"] == attempt["error_code"]
    assert not job["retryable"] and job["next_attempt_at"] is None and job["retry_count"] == 1
    failure = job["checkpoint"]["rewrite_failure"]
    assert failure["attempt_id"] == str(attempt["rewrite_attempt_id"])
    assert (attempt["provider"], attempt["model"]) == ("openai", "gpt-6.1-terra")
    assert failure["code"] == code and failure["diagnostics"]["http_status"] == status
    assert "PRIVATE_PROVIDER_BODY" not in str(failure)


@pytest.mark.parametrize("failure, code", [
    (TimeoutError, "OPENAI_TIMEOUT"), (ConnectionResetError, "OPENAI_CONNECTION_ERROR"),
])
def test_timeout_after_dispatch_keeps_unknown_delivery_consumed(runtime, failure, code):
    from autodata_ingestion.article_lifecycle import run_article_worker_once

    def timeout(*args, **kwargs):
        raise failure("SECRET_PROMPT_LICENSED_SOURCE_BODY")
    runtime.ensure()
    client = runtime.terra_client(transport=timeout)
    run_article_worker_once(runtime.repo,worker_id=uuid4(),registry=runtime.registry,
        object_store=runtime.objects,model_client=client,job_id=runtime.current_job_id())
    with runtime.repo.connect() as conn:
        attempt=conn.execute("SELECT * FROM canonical_article_rewrite_attempts").fetchone()
        job=conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",(runtime.current_job_id(),)).fetchone()
    assert attempt["status"] == "ambiguous" and attempt["dispatched_at"] is not None
    assert attempt["response"] is None and attempt["error_code"] == "MODEL_DELIVERY_AMBIGUOUS"
    assert job["retry_count"] == 1 and job["error_code"] == "MODEL_TRANSPORT_FAILED"
    diagnostic = job["checkpoint"]["rewrite_failure"]
    assert (attempt["provider"], attempt["model"]) == ("openai", "gpt-6.1-terra")
    assert diagnostic["code"] == code
    assert diagnostic["diagnostics"]["stage"] == "transport"
    assert diagnostic["attempt_id"] == str(attempt["rewrite_attempt_id"])
    assert "SECRET_PROMPT_LICENSED_SOURCE_BODY" not in str(diagnostic)


@pytest.mark.parametrize("change", [None, {"state":"dispatched"}, {"dispatches_consumed":1}, {"lease_token":-1}, {"max_additional_dispatches":2}])
def test_exact_recovery_dispatch_consumes_marker_atomically_once(runtime, change):
    from autodata_ingestion import article_lifecycle_store as store
    from autodata_ingestion.article_lifecycle import _live
    from autodata_ingestion.source_job_persistence import claim_source_job
    from autodata_ingestion.procedure_normalize import normalize_procedure_article
    from psycopg.types.json import Jsonb
    runtime.ensure()
    lease=claim_source_job(runtime.repo,worker_id=uuid4(),job_id=runtime.current_job_id())
    store.store_captured_source(runtime.repo,lease,projection_capture(runtime,lease))
    lease=_live(runtime.repo,lease)
    source=store.load_source_revision(runtime.repo,lease.source_revision_id)
    document=normalize_procedure_article(source.as_article())["normalized_document"]
    store.save_normalized_input(runtime.repo,lease,{"normalized_document":document})
    attempt=store.prepare_rewrite_attempt(runtime.repo,lease,document,context=source.vehicle,model="mercury-3")
    marker={"version":1,"state":"prepared","lease_token":lease.token,"max_additional_dispatches":1,"dispatches_consumed":0}
    marker.update(change or {})
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE source_fetch_jobs SET checkpoint=checkpoint||%s WHERE source_fetch_job_id=%s",(Jsonb({"bankone_exact_recovery":marker}),lease.job_id))
    if change:
        with pytest.raises(ValueError, match="RECOVERY_DISPATCH_BLOCKED"):
            store.mark_rewrite_dispatched(runtime.repo,lease,attempt)
    else:
        store.mark_rewrite_dispatched(runtime.repo,lease,attempt)
        with pytest.raises(ValueError):
            store.mark_rewrite_dispatched(runtime.repo,lease,attempt)
    with runtime.repo.connect() as conn:
        saved=conn.execute("SELECT checkpoint FROM source_fetch_jobs WHERE source_fetch_job_id=%s",(lease.job_id,)).fetchone()["checkpoint"]["bankone_exact_recovery"]
        status=conn.execute("SELECT status FROM canonical_article_rewrite_attempts WHERE rewrite_attempt_id=%s",(attempt,)).fetchone()["status"]
    assert status == ("prepared" if change else "dispatched")
    assert saved == (marker if change else {**marker,"state":"dispatched","dispatches_consumed":1})


@pytest.mark.parametrize("mutation", ["prompt_hash", "source", "context", "response", "model"])
def test_automatic_saved_candidate_rejects_tampered_bound_evidence(runtime, mutation):
    from psycopg.types.json import Jsonb
    from autodata_ingestion import article_lifecycle_store as store
    from autodata_ingestion.article_lifecycle_types import digest_json
    from autodata_ingestion.source_job_persistence import claim_source_job
    ensure = automatic_runtime(runtime, "bankone")
    ensure(); runtime.pause("after_model_result_commit"); runtime.start_workers(1); runtime.await_barrier()
    job = runtime.current_job_id(); runtime.kill_worker(); runtime.expire_lease(job)
    lease = claim_source_job(runtime.repo, worker_id=uuid4(), job_id=job)
    candidate = store.load_candidate(runtime.repo, lease)
    validation = store.validate_saved_candidate(runtime.repo, lease, candidate)
    assert validation.passed
    store.store_validation(runtime.repo, lease, validation)
    with runtime.repo.connect() as conn:
        if mutation == "prompt_hash":
            conn.execute("UPDATE canonical_article_rewrite_attempts SET prompt_hash=%s WHERE canonical_article_revision_id=%s", ("0" * 64, candidate["canonical_article_revision_id"]))
            conn.execute("UPDATE canonical_article_revisions SET model_metadata=%s WHERE canonical_article_revision_id=%s", (Jsonb({**candidate["model_metadata"], "prompt_hash": "0" * 64}), candidate["canonical_article_revision_id"]))
        elif mutation == "source":
            changed = deepcopy(candidate["normalized_source_document"])
            changed["blocks"][0]["source_order"] += 1
            conn.execute("UPDATE canonical_article_revisions SET normalized_source_document=%s,normalized_source_hash=%s WHERE canonical_article_revision_id=%s", (Jsonb(changed), digest_json(changed), candidate["canonical_article_revision_id"]))
        elif mutation == "context":
            from psycopg.errors import RaiseException
            with pytest.raises(RaiseException, match="immutable article lifecycle record"):
                conn.execute("UPDATE canonical_article_source_observations SET captured_context=jsonb_set(captured_context,'{vehicle}',%s) WHERE source_revision_id=%s", (Jsonb({"vehicle": "changed routing context"}), candidate["source_revision_id"]))
            conn.rollback()
        elif mutation == "response":
            row = conn.execute("SELECT response FROM canonical_article_rewrite_attempts WHERE canonical_article_revision_id=%s", (candidate["canonical_article_revision_id"],)).fetchone()
            changed = row["response"]; changed["introduction"] = "This article covers taking off the pump."
            conn.execute("UPDATE canonical_article_rewrite_attempts SET response=%s,response_hash=%s WHERE canonical_article_revision_id=%s", (Jsonb(changed), digest_json(changed), candidate["canonical_article_revision_id"]))
        else:
            conn.execute("UPDATE canonical_article_revisions SET model_metadata=%s WHERE canonical_article_revision_id=%s", (Jsonb({**candidate["model_metadata"], "model": "unbound-model"}), candidate["canonical_article_revision_id"]))
    if mutation == "context":
        assert store.validate_saved_candidate(runtime.repo, lease, store.load_candidate(runtime.repo, lease)).passed
    else:
        with pytest.raises(ValueError, match="binding"):
            store.validate_saved_candidate(runtime.repo, lease, store.load_candidate(runtime.repo, lease))
        with pytest.raises(ValueError, match="binding"):
            store.publish_article_revision(runtime.repo, lease, candidate["canonical_article_revision_id"])
    assert runtime.read_current()["content_origin"] == "source"
    assert runtime.model.calls == 1


# The rollout worker never invokes the generic queue poller. These tests run
# against isolated PostgreSQL and real fixture HTTP/S3, never application data.
def new_article_rollout(repo, tmp_path, *, continuous=False):
    import os
    from autodata_ingestion.new_article_worker import RolloutState, database_now
    directory = tmp_path / 'rollout'
    directory.mkdir(mode=0o700)
    state = RolloutState(directory, source_sha='a' * 40, owner_uid=os.getuid(), continuous=continuous)
    state.initialize(database_now(repo)); state.set_enabled(True)
    return state


def new_pristine_article(repo, vehicle, *, provider='bankone', source_vehicle_ref='fixture-vehicle', descriptor=None, snapshot=None):
    from lifecycle_support import seed_snapshot
    from autodata_ingestion.article_lifecycle_types import ArticleKey
    from autodata_ingestion.article_lifecycle_store import upsert_article_descriptor
    from autodata_ingestion.source_job_persistence import ensure_article_job
    key = ArticleKey(provider, vehicle, None, source_vehicle_ref, 'new-' + uuid4().hex)
    article = upsert_article_descriptor(repo, key, descriptor or {'title':'Pump','body_resource_ref':'body'},
        snapshot or seed_snapshot(repo), 0, rewrite_profile_version='full-prose-auto-v1')
    job = ensure_article_job(repo, article, normalization_version='ordered-article-v1', rewrite_profile_version='full-prose-auto-v1').job_id
    return article, job


@pytest.mark.parametrize('continuous',[False,True])
def test_new_article_worker_pristine_only_and_historical_rows_unchanged(fresh_database, tmp_path, continuous):
    from lifecycle_support import seed_vehicle
    from autodata_ingestion.new_article_worker import reserve_next_job
    repo = fresh_database(); vehicle = seed_vehicle(repo)
    old_article, old_job = new_pristine_article(repo, vehicle)
    with new_article_rollout(repo, tmp_path, continuous=continuous) as state:
        cases = [
            ('old_article', "UPDATE canonical_articles SET created_at='2000-01-01' WHERE canonical_article_id=%s", 'article'),
            ('old_job', "UPDATE source_fetch_jobs SET created_at='2000-01-01' WHERE source_fetch_job_id=%s", 'job'),
            ('generation', 'UPDATE canonical_articles SET request_generation=1 WHERE canonical_article_id=%s', 'article'),
            ('job_generation', 'UPDATE source_fetch_jobs SET request_generation=1 WHERE source_fetch_job_id=%s', 'job'),
            ('profile', "UPDATE source_fetch_jobs SET rewrite_profile_version='full-prose-review-v1' WHERE source_fetch_job_id=%s", 'job'),
            ('retired', "UPDATE canonical_articles SET membership_status='retired' WHERE canonical_article_id=%s", 'article'),
            ('takedown', "UPDATE canonical_articles SET takedown_status='takedown' WHERE canonical_article_id=%s", 'article'),
            ('owner', 'UPDATE canonical_articles SET current_job_id=NULL WHERE canonical_article_id=%s', 'article'),
            ('retry', 'UPDATE source_fetch_jobs SET retry_count=1 WHERE source_fetch_job_id=%s', 'job'),
            ('token', 'UPDATE source_fetch_jobs SET lease_token=1 WHERE source_fetch_job_id=%s', 'job'),
            ('error', "UPDATE source_fetch_jobs SET error_code='FROZEN_ERROR' WHERE source_fetch_job_id=%s", 'job'),
            ('last_error', "UPDATE source_fetch_jobs SET last_error='{}' WHERE source_fetch_job_id=%s", 'job'),
            ('checkpoint', "UPDATE source_fetch_jobs SET checkpoint='{\"bankone_exact_recovery\":{}}' WHERE source_fetch_job_id=%s", 'job'),
            ('scheduled', "UPDATE source_fetch_jobs SET next_attempt_at=clock_timestamp()+interval '1 second' WHERE source_fetch_job_id=%s", 'job'),
            ('failed', "UPDATE source_fetch_jobs SET status='failed',retry_count=2,max_attempts=2 WHERE source_fetch_job_id=%s", 'job'),
            ('dead_letter', "UPDATE source_fetch_jobs SET status='dead_letter',retry_count=2,max_attempts=2 WHERE source_fetch_job_id=%s", 'job'),
            ('parked', "UPDATE source_fetch_jobs SET status='failed',error_code='MODEL_NOT_CONFIGURED' WHERE source_fetch_job_id=%s", 'job'),
            ('processing', "UPDATE source_fetch_jobs SET status='processing',lease_owner=gen_random_uuid(),lease_token=1,heartbeat_at=clock_timestamp(),lease_expires_at=clock_timestamp()-interval '1 second' WHERE source_fetch_job_id=%s", 'job'),
        ]
        for name, sql, owner in cases:
            if continuous and name == 'old_article':continue
            article, job = new_pristine_article(repo, vehicle)
            with repo.connect() as conn: conn.execute(sql, (article if owner == 'article' else job,))
        # Attempt evidence alone is disqualifying, even if someone reset job counters.
        article, job = new_pristine_article(repo, vehicle)
        with repo.connect() as conn:
            conn.execute("""INSERT INTO canonical_article_rewrite_attempts(rewrite_attempt_id,source_fetch_job_id,lease_token,attempt_number,provider,model,profile_version,prompt_hash,input_hash,status)
                VALUES (%s,%s,1,1,'fixture','mercury-3','full-prose-auto-v1',%s,%s,'ambiguous')""", (uuid4(),job,'0'*64,'0'*64))
            before_jobs = conn.execute('SELECT * FROM source_fetch_jobs ORDER BY source_fetch_job_id').fetchall()
            before_articles = conn.execute('SELECT * FROM canonical_articles ORDER BY canonical_article_id').fetchall()
            before_attempts = conn.execute('SELECT * FROM canonical_article_rewrite_attempts').fetchall()
        admitted = [new_pristine_article(repo, vehicle, provider=p)[1] for p in ('bankone','banktwo')]
        if continuous:
            with repo.connect() as conn:
                conn.execute("UPDATE canonical_articles SET created_at='2000-01-01' WHERE current_job_id=ANY(%s)",(admitted,))
        assert [reserve_next_job(repo,state),reserve_next_job(repo,state)] == admitted
        assert reserve_next_job(repo,state) is None
        with repo.connect() as conn:
            assert conn.execute('SELECT * FROM source_fetch_jobs WHERE NOT(source_fetch_job_id=ANY(%s)) ORDER BY source_fetch_job_id',(admitted,)).fetchall() == before_jobs
            assert conn.execute('SELECT * FROM canonical_articles WHERE NOT(current_job_id=ANY(%s)) OR current_job_id IS NULL ORDER BY canonical_article_id',(admitted,)).fetchall() == before_articles
            assert conn.execute('SELECT * FROM canonical_article_rewrite_attempts').fetchall() == before_attempts
            assert all(row['max_attempts']==1 and row['retry_count']==0 for row in conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=ANY(%s)',(admitted,)).fetchall())


def test_continuous_reservation_filters_busy_providers_and_preserves_last_quota_slot(fresh_database, tmp_path):
    from autodata_ingestion.new_article_worker import _reserve_next_article, database_now
    from lifecycle_support import seed_vehicle

    repo = fresh_database()
    vehicle = seed_vehicle(repo)
    with new_article_rollout(repo, tmp_path, continuous=True) as state:
        first, second, other = [new_pristine_article(repo, vehicle, provider=provider)[1]
                                for provider in ("bankone", "bankone", "banktwo")]
        now = database_now(repo)
        for _ in range(8):
            assert state.reserve(uuid4(), now)
        assert _reserve_next_article(repo, state, providers=["unapproved"]) is None
        assert _reserve_next_article(repo, state, providers=["banktwo"]) == (other, "banktwo")
        assert _reserve_next_article(repo, state, providers=["bankone", "banktwo"]) == (first, "bankone")
        assert _reserve_next_article(repo, state, providers=["bankone"]) is None
        assert len(state.read()["reservations"]) == 10
        with repo.connect() as conn:
            queued = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (second,)).fetchone()
        assert queued["status"] == "pending" and queued["checkpoint"] == {} and queued["retry_count"] == 0


def prepare_new_article_runtime(runtime, tmp_path, monkeypatch, *, continuous=False):
    from autodata_ingestion.new_article_worker import configured_model
    automatic_runtime(runtime,'bankone')
    state = new_article_rollout(runtime.repo,tmp_path,continuous=continuous)
    runtime.stack.callback(state.__exit__,None,None,None)
    with runtime.repo.connect() as conn:
        original = conn.execute('SELECT * FROM canonical_articles WHERE canonical_article_id=%s',(runtime.article_id,)).fetchone()
    article, job = new_pristine_article(runtime.repo,runtime.vehicle,
        source_vehicle_ref=original['source_vehicle_ref'],descriptor=original['descriptor'],snapshot=original['descriptor_source_snapshot_id'])
    runtime.article_id = article; runtime.articles['bankone'] = article
    if continuous:
        with runtime.repo.connect() as conn:conn.execute("UPDATE canonical_articles SET created_at='2000-01-01' WHERE canonical_article_id=%s",(article,))
    for name,value in runtime.env.items():
        monkeypatch.setenv(name,value)
    return state, job, configured_model()


@pytest.mark.parametrize('continuous',[False,True])
def test_new_article_worker_commits_cap_before_exact_claim_and_publishes_unreviewed(runtime,tmp_path,monkeypatch,continuous):
    from autodata_ingestion import article_lifecycle
    from autodata_ingestion.new_article_worker import dispatch_next
    state, job, model = prepare_new_article_runtime(runtime,tmp_path,monkeypatch,continuous=continuous)
    original = article_lifecycle.run_article_worker_once
    calls = []
    def checked(repo, **kwargs):
        assert kwargs['job_id']==job
        # Separate real connection proves cap and state are durable before claim.
        with repo.connect() as conn:
            row=conn.execute('SELECT max_attempts,retry_count FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()
        assert row=={'max_attempts':1,'retry_count':0}
        assert state.read()['reservations'][0]['job_id']==str(job)
        calls.append(job)
        return original(repo,**kwargs)
    monkeypatch.setattr(article_lifecycle,'run_article_worker_once',checked)
    kwargs=dict(worker_id=uuid4(),registry=runtime.registry,object_store=runtime.objects,model_client=model)
    assert dispatch_next(runtime.repo,state,**kwargs)
    assert calls==[job] and runtime.model.calls==1
    current=runtime.read_current()
    assert current['content_origin']=='canonical' and current['review_status']=='UNREVIEWED'
    revision=current['canonical_revision_id']; assert revision
    assert not dispatch_next(runtime.repo,state,**kwargs)
    assert runtime.model.calls==1
    runtime.reset_counters()
    for _ in range(10): assert runtime.read_current()['canonical_revision_id']==revision
    assert runtime.counters()=={'source':0,'asset':0,'model':0,'schedule':0}


@pytest.mark.parametrize('point',['reserved_before_sql','sql_commit_failure','committed_before_claim','after_model_dispatch','after_model_result_commit'])
def test_new_article_worker_crash_reservation_never_dispatches_again(runtime,tmp_path,monkeypatch,point):
    from autodata_ingestion import new_article_worker as worker
    state, job, model = prepare_new_article_runtime(runtime,tmp_path,monkeypatch)
    kwargs=dict(worker_id=uuid4(),registry=runtime.registry,object_store=runtime.objects,model_client=model)
    if point=='reserved_before_sql':
        original=state.reserve
        def reserve_then_crash(*args,**kwargs):
            result=original(*args,**kwargs)
            assert result
            raise RuntimeError('crash')
        with monkeypatch.context() as patch:
            patch.setattr(state,'reserve',reserve_then_crash)
            with pytest.raises(RuntimeError,match='crash'): worker.dispatch_next(runtime.repo,state,**kwargs)
    elif point=='sql_commit_failure':
        from contextlib import contextmanager
        class CommitFailure:
            @contextmanager
            def connect(self):
                with runtime.repo.connect() as conn:
                    yield conn
                    raise RuntimeError('commit failed')
        with pytest.raises(RuntimeError,match='commit failed'):
            worker.dispatch_next(CommitFailure(),state,**kwargs)
    elif point=='committed_before_claim':
        assert worker.reserve_next_job(runtime.repo,state)==job
    else:
        def crash(name):
            if name==point: raise RuntimeError('crash')
        with pytest.raises(RuntimeError,match='crash'):
            worker.dispatch_next(runtime.repo,state,**kwargs,hooks=crash)
        runtime.expire_lease(job)
    calls=runtime.model.calls
    assert calls==(1 if point=='after_model_result_commit' else 0)
    # Reopen actual persisted state as a restarted worker, not an in-memory flag.
    import os
    with worker.RolloutState(state.directory,source_sha='a'*40,owner_uid=os.getuid()) as restarted:
        assert not worker.dispatch_next(runtime.repo,restarted,**kwargs)
    assert runtime.model.calls==calls
    with runtime.repo.connect() as conn:
        row=conn.execute('SELECT max_attempts,retry_count FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()
    assert row['retry_count'] <= 1
    if point not in ('reserved_before_sql','sql_commit_failure'): assert row['max_attempts']==1


def test_new_article_worker_disable_during_inflight_and_failed_source_fallback(runtime,tmp_path,monkeypatch):
    from autodata_ingestion.new_article_worker import dispatch_next
    state,job,model=prepare_new_article_runtime(runtime,tmp_path,monkeypatch)
    # Invalid automatic output must remain readable source, without replay.
    def fail(*args,**kwargs): raise TimeoutError('uncertain delivery')
    bad = runtime.terra_client(transport=fail)
    def disable(name):
        if name=='after_source_commit': state.set_enabled(False)
    kwargs=dict(worker_id=uuid4(),registry=runtime.registry,object_store=runtime.objects,model_client=bad)
    assert dispatch_next(runtime.repo,state,**kwargs,hooks=disable)
    current=runtime.read_current()
    assert current['content_origin']=='source' and current['canonical_revision_id'] is None
    assert 'Remove the pump' in current['body']
    with runtime.repo.connect() as conn:
        before=conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()
    assert before['retry_count']==before['max_attempts']==1 and before['status']=='dead_letter'
    state.set_enabled(True)
    assert not dispatch_next(runtime.repo,state,**kwargs)
    with runtime.repo.connect() as conn:
        assert conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()==before


def test_new_article_worker_disable_drains_a_committed_admission(runtime, tmp_path, monkeypatch):
    from autodata_ingestion.new_article_worker import _dispatch_reserved_job, _reserve_next_article

    state, job, model = prepare_new_article_runtime(runtime, tmp_path, monkeypatch, continuous=True)
    assert _reserve_next_article(runtime.repo, state, providers=["bankone"]) == (job, "bankone")
    state.set_enabled(False)
    assert _dispatch_reserved_job(
        runtime.repo, state, job, worker_id=uuid4(), provider="bankone", registry=runtime.registry,
        object_store=runtime.objects, model_client=model,
    )
    assert runtime.read_current()["processing_state"] == "completed"
    assert runtime.model.calls == 1
    assert _reserve_next_article(runtime.repo, state) is None


def test_continuous_capture_passes_same_supplier_while_first_rewrite_waits(runtime, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from lifecycle_support import seed_configuration
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs
    from autodata_ingestion.new_article_worker import configured_model, run_new_article_worker
    from autodata_ingestion.source_job_persistence import ensure_article_job

    provider = "bankone"
    automatic_runtime(runtime, provider)
    config = seed_configuration(runtime.repo, runtime.vehicle)
    with runtime.repo.connect() as conn:
        conn.execute("UPDATE vehicle_configurations SET trim='Touring' WHERE vehicle_configuration_id=%s", (config,))
    runtime.servers[provider].pages = [{"complete": True, "articles": [
        {"opaque_ref": reference, "title": title, "resource_ref": "body", "asset_resource_refs": []}
        for reference, title in (("first/pump", "Pump A"), ("second/pump", "Pump B"))
    ]}]
    for job in ensure_article_catalog_jobs(runtime.repo, vehicle_id=runtime.vehicle, vehicle_configuration_id=config):
        assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
                                       object_store=runtime.objects, model_client=None, job_id=job.job_id)
    with runtime.repo.connect() as conn:
        rows = conn.execute("""
            SELECT canonical_article_id FROM canonical_articles
            WHERE vehicle_configuration_id=%s AND provider_slug=%s ORDER BY title
        """, (config, provider)).fetchall()
    first_article, second_article = [row["canonical_article_id"] for row in rows]
    runtime.reset_counters()
    state = new_article_rollout(runtime.repo, tmp_path, continuous=True)
    runtime.stack.callback(state.__exit__, None, None, None)
    for name, value in runtime.env.items():
        monkeypatch.setenv(name, value)
    delegate = configured_model()
    model_entered, release_model, stop = Event(), Event(), Event()

    class HeldModel:
        _model = delegate._model
        calls = 0

        def complete_json(self, prompt):
            self.calls += 1
            if self.calls == 1:
                model_entered.set()
                assert release_model.wait(20)
            return delegate.complete_json(prompt)

    def queue(article):
        return ensure_article_job(runtime.repo, article, normalization_version="ordered-article-v1",
                                  rewrite_profile_version="full-prose-auto-v1").job_id

    def read_job(job_id):
        with runtime.repo.connect() as conn:
            return conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job_id,)).fetchone()

    def second_source_parked():
        row = read_job(second_job)
        return row if row["source_revision_id"] and row["error_code"] == "MODEL_NOT_CONFIGURED" else None

    first_job = queue(first_article)
    model = HeldModel()
    with ThreadPoolExecutor(max_workers=1) as executor:
        pump = executor.submit(run_new_article_worker, runtime.repo, state, registry=runtime.registry,
                               object_store=runtime.objects, model_client=model, stop=stop)
        try:
            assert model_entered.wait(10), runtime.diagnostics()
            second_job = queue(second_article)
            parked = runtime.wait_for(second_source_parked)
            runtime.article_id = second_article
            view = runtime.read_current()
            assert view["availability"] == "available" and view["content_origin"] == "source"
            assert view["source_revision_id"] == parked["source_revision_id"] and "Remove the pump" in view["body"]
            assert runtime.counters()["source"] == 2 and model.calls == 1
            with runtime.repo.connect() as conn:
                assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 1
            release_model.set()
            runtime.wait_for(lambda: all(read_job(job)["status"] == "completed" for job in (first_job, second_job)))
        finally:
            stop.set()
            release_model.set()
        assert pump.result(timeout=4) == 0
    assert runtime.counters()["source"] == model.calls == 2
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 2
    assert len(state.read()["reservations"]) == 2


def test_continuous_paid_overflow_preserves_ledger_and_provider_cooldown(runtime, tmp_path, monkeypatch):
    from datetime import timedelta

    from autodata_ingestion import commerce_service as commerce
    from autodata_ingestion.article_lifecycle_store import upsert_article_descriptor
    from autodata_ingestion.article_lifecycle_types import ArticleKey
    from autodata_ingestion.new_article_worker import (
        ARTICLE_ACTIVITY_POLL_SECONDS, _CooldownConnector, _paid_source_poll_timeout,
        _reserve_next_article, database_now,
    )
    from autodata_ingestion.source_connector_client import SourceConnectorError
    from autodata_ingestion.source_job_persistence import claim_source_job, ensure_article_job
    from lifecycle_support import seed_configuration, seed_snapshot
    from test_commerce_simulation import account, call, setup_env

    repo = runtime.repo
    configuration = seed_configuration(repo, runtime.vehicle, engine_displacement_l=2)
    other_config = seed_configuration(repo, runtime.vehicle, engine_displacement_l=3)
    descriptor = seed_snapshot(repo, b"paid source descriptor")
    state = new_article_rollout(repo, tmp_path, continuous=True)
    runtime.stack.callback(state.__exit__, None, None, None)
    now = database_now(repo)
    for _ in range(10):
        assert state.reserve(uuid4(), now)
    before = state.read()

    def queue(provider, config, reference):
        key = ArticleKey(provider, runtime.vehicle, config, "source-vehicle", reference)
        article = upsert_article_descriptor(repo, key, {"title": reference}, descriptor, 0,
                                            rewrite_profile_version="full-prose-auto-v1")
        return ensure_article_job(repo, article, normalization_version="ordered-article-v1",
                                  rewrite_profile_version="full-prose-auto-v1").job_id

    queue("bankone", other_config, "unowned")
    first = queue("bankone", configuration, "first")
    second = queue("bankone", configuration, "second")
    other = queue("banktwo", configuration, "other-bank")
    assert _reserve_next_article(repo, state, paid_overflow=True) is None
    setup_env(monkeypatch)
    service = commerce.configured_commerce(connection_factory=repo.connect)
    receipt = call(service, "checkouts", dict(account(repo), configuration_id=str(configuration),
                   region="US", expected_mode="simulation", terms_version=commerce.TERMS,
                   idempotency_key=str(uuid4())))
    assert receipt["state"] == "owned"

    assert _reserve_next_article(repo, state) is None
    assert _reserve_next_article(repo, state, providers=["bankone"], paid_overflow=True) == (first, "bankone")
    assert _reserve_next_article(repo, state, providers=["bankone"], paid_overflow=True) is None
    # The generic claimant cannot deliver any exact reserved job.
    assert claim_source_job(repo, worker_id=uuid4()).job_id != first

    class LimitedConnector:
        provider = "bankone"

        def read_resource(self, resource_ref, *, timeout):
            raise SourceConnectorError("RATE_LIMITED", retryable=True, retry_after_seconds=120)

    with pytest.raises(SourceConnectorError) as limited:
        _CooldownConnector(LimitedConnector(), repo, first).read_resource("optional-picture", timeout=2)
    assert limited.value.code == "RATE_LIMITED"
    with repo.connect() as conn:
        origin = conn.execute("""UPDATE source_fetch_jobs SET checkpoint=
            checkpoint||'{"paid_source_reserved_at":"2020-01-01T00:00:00Z"}'::jsonb
            WHERE source_fetch_job_id=%s RETURNING checkpoint""", (first,)).fetchone()["checkpoint"]
        assert origin.get("source_cooldown_until")
    assert _reserve_next_article(repo, state, providers=["bankone"], paid_overflow=True) is None
    assert _reserve_next_article(repo, state, providers=["banktwo"], paid_overflow=True) == (other, "banktwo")
    cooldown_expiry = database_now(repo) - timedelta(seconds=1)
    with repo.connect() as conn:
        conn.execute("""UPDATE source_fetch_jobs SET checkpoint=checkpoint||
                     jsonb_build_object('source_cooldown_until', %s::timestamptz)
                     WHERE source_fetch_job_id=%s""", (cooldown_expiry, first))
    assert _paid_source_poll_timeout(
        repo, ["bankone"], eligibility_started_at=cooldown_expiry - timedelta(seconds=1),
    ) == 0.01
    assert _paid_source_poll_timeout(
        repo, ["bankone"], eligibility_started_at=cooldown_expiry,
    ) == ARTICLE_ACTIVITY_POLL_SECONDS
    assert _reserve_next_article(repo, state, providers=["bankone"], paid_overflow=True) == (second, "bankone")
    assert state.read() == before



def new_article_uncertain_delivery_child(repo, directory, env, arrived):
    """Hold a real HTTP response after delivery, before saving it, until SIGKILL."""
    import os
    import time
    from urllib.request import urlopen
    from urllib.parse import urlsplit
    from autodata_ingestion.new_article_worker import RolloutState, dispatch_next
    from autodata_ingestion.openai_terra import OpenAITerraClient
    from autodata_ingestion.worker import ArticleObjectStore
    from autodata_ingestion.source_connector_client import source_connector_registry
    os.environ.clear();os.environ.update(env)
    def transport(request, timeout):
        response = urlopen(request,timeout=timeout)
        arrived.set()
        time.sleep(30)
        return response
    parsed=urlsplit(env['AUTODATA_S3_ENDPOINT'])
    objects=ArticleObjectStore(endpoint=parsed.netloc,access_key=env['AUTODATA_S3_ACCESS_KEY'],
        secret_key=env['AUTODATA_S3_SECRET_KEY'],bucket=env['AUTODATA_SOURCE_BUCKET'])
    model=OpenAITerraClient.from_environment(transport=transport)
    with RolloutState(directory,source_sha='a'*40,owner_uid=os.getuid()) as state, state.worker_lock():
        dispatch_next(repo,state,worker_id=uuid4(),registry=source_connector_registry(include_defaults=False),
            object_store=objects,model_client=model)


def test_new_article_worker_actual_process_death_after_http_never_replays(runtime,tmp_path,monkeypatch):
    import multiprocessing
    from autodata_ingestion.new_article_worker import dispatch_next
    state,job,model=prepare_new_article_runtime(runtime,tmp_path,monkeypatch)
    ctx=multiprocessing.get_context('spawn'); arrived=ctx.Event()
    child=ctx.Process(target=new_article_uncertain_delivery_child,args=(runtime.repo,state.directory,runtime.env,arrived))
    child.start()
    try:
        assert arrived.wait(15),runtime.diagnostics()
        assert runtime.model.calls==1
    finally:
        child.kill();child.join(timeout=5)
    assert not child.is_alive()
    runtime.expire_lease(job)
    with runtime.repo.connect() as conn:
        before=conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()
        attempts=conn.execute('SELECT * FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s',(job,)).fetchall()
    assert before['retry_count']==before['max_attempts']==1
    assert attempts[0]['status']=='dispatched' and attempts[0]['response'] is None
    with state.worker_lock():
        assert not dispatch_next(runtime.repo,state,worker_id=uuid4(),registry=runtime.registry,object_store=runtime.objects,model_client=model)
    assert runtime.model.calls==1
    with runtime.repo.connect() as conn:
        assert conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()==before
        assert conn.execute('SELECT * FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s',(job,)).fetchall()==attempts


def test_new_article_worker_stop_after_reservation_prevents_exact_dispatch(runtime,tmp_path,monkeypatch):
    from threading import Event
    from autodata_ingestion.new_article_worker import dispatch_next
    state,job,model=prepare_new_article_runtime(runtime,tmp_path,monkeypatch)
    stop=Event();original=state.reserve
    def stop_after_reserve(*args,**kwargs):
        result=original(*args,**kwargs)
        stop.set()
        return result
    monkeypatch.setattr(state,'reserve',stop_after_reserve)
    assert not dispatch_next(runtime.repo,state,worker_id=uuid4(),registry=runtime.registry,
        object_store=runtime.objects,model_client=model,stop=stop)
    assert state.read()['reservations'][0]['job_id']==str(job)
    assert runtime.model.calls==0
    with runtime.repo.connect() as conn:
        row=conn.execute('SELECT status,retry_count,max_attempts FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()
    assert row=={'status':'pending','retry_count':0,'max_attempts':1}


def test_new_article_worker_shutdown_before_model_keeps_source_without_attempt(runtime, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.new_article_worker import reserve_next_job

    state, job, model = prepare_new_article_runtime(runtime, tmp_path, monkeypatch, continuous=True)
    assert reserve_next_job(runtime.repo, state) == job

    @contextmanager
    def stopping():
        yield False

    assert run_article_worker_once(
        runtime.repo, worker_id=uuid4(), registry=runtime.registry, object_store=runtime.objects,
        model_client=model, job_id=job, model_slot=stopping,
    )
    current = runtime.read_current()
    assert current["availability"] == "available" and current["content_origin"] == "source"
    assert current["processing_error_code"] == "REWRITE_WORKER_STOPPED"
    assert runtime.model.calls == 0
    with runtime.repo.connect() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM canonical_article_rewrite_attempts WHERE source_fetch_job_id=%s", (job,),
        ).fetchone()["n"]
        saved = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job,)).fetchone()
    assert count == 0 and saved["status"] == "dead_letter" and saved["retry_count"] == saved["max_attempts"] == 1
    assert reserve_next_job(runtime.repo, state) is None


class NoModelCalls:
    def complete_json(self, prompt):
        raise AssertionError('zero-slot server method must not call a model')


def server_zero_slot_runtime(runtime, provider='bankone'):
    ensure = automatic_runtime(runtime, provider)
    runtime.servers[provider].body(b'<maintenance_schedule title="Cover references"><operation id="OP-1" name="Inspection"><component id="CP-1" name="Cover"><notes>Source inspection reference.</notes></component></operation></maintenance_schedule>', media_type='application/xml')
    job = ensure().job_id
    with runtime.repo.connect() as conn:
        conn.execute('UPDATE source_fetch_jobs SET max_attempts=1 WHERE source_fetch_job_id=%s', (job,))
    return job


def assert_zero_slot_held_for_review(runtime, job, *, structured=True):
    from autodata_ingestion import procedure_rewrite_auto as auto

    state = runtime.read_current()
    assert state["processing_state"] == "needs_review"
    expected_error = "REWRITE_WORDING_BELOW_90" if structured else "REWRITE_WORDING_UNSCORABLE"
    assert state["processing_error_code"] == expected_error
    assert state["content_origin"] == "source" and state["availability"] == "available"
    assert state["canonical_revision_id"] is None
    with runtime.repo.connect() as conn:
        saved = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job,)).fetchone()
        row, = conn.execute("SELECT * FROM canonical_article_revisions").fetchall()
        source = conn.execute(
            "SELECT source_document FROM canonical_article_source_revisions WHERE source_revision_id=%s",
            (state["source_revision_id"],),
        ).fetchone()
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_reviews").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 0

    assert saved["status"] == "needs_review" and saved["error_code"] == expected_error
    assert not saved["retryable"] and saved["next_attempt_at"] is None and saved["lease_owner"] is None
    assert row["source_revision_id"] == saved["source_revision_id"] == state["source_revision_id"]
    assert state["document"] == source["source_document"]
    assert row["status"] == "validated" and row["published_at"] is None
    checkpoint = saved["checkpoint"]
    quality = checkpoint["workshop_quality"]
    assert quality["revision_id"] == checkpoint["candidate_revision_id"] == str(row["canonical_article_revision_id"])
    assert quality["new_phrases"] == 0
    if structured:
        # The maintenance note has no model slot. The structured reader still
        # scores its unchanged alert independently before publication.
        assert quality["phrases"] > 0 and quality["below_minimum"]
        assert quality["fields_below_minimum"] == ["safety_and_alerts/0/text"]
    else:
        assert quality["phrases"] == 0 and "fields_below_minimum" not in quality
    assert checkpoint["validation_hash"] == row["validation_hash"]
    expected, metadata = auto.build_source_preserving_candidate(row["normalized_source_document"])
    assert row["canonical_document"] == expected and row["model_metadata"] == metadata
    assert row["validation_report"]["transformation_method"] == auto.SOURCE_PRESERVING_METHOD
    assert row["validation_report"]["model_calls"] == 0 and row["validation_report"]["complete_rewrite"] is False
    assert runtime.counters() == {"source": 1, "asset": 0, "model": 0, "schedule": 1}
    return saved


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
@pytest.mark.parametrize("missing_model", [False, True])
def test_server_zero_slot_holds_for_review_without_model_or_attempt(runtime, provider, missing_model):
    from autodata_ingestion.article_lifecycle import run_article_worker_once

    job = server_zero_slot_runtime(runtime, provider)
    assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
        object_store=runtime.objects, model_client=None if missing_model else NoModelCalls(), job_id=job)
    assert_zero_slot_held_for_review(runtime, job)
    assert not run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
        object_store=runtime.objects, model_client=NoModelCalls(), job_id=job)


def test_server_zero_slot_without_structured_extraction_is_unscorable(runtime, monkeypatch):
    from autodata_ingestion.article_lifecycle import run_article_worker_once

    monkeypatch.setattr("autodata_ingestion.universal_validation.prepare_extraction", lambda *_: None)
    job = server_zero_slot_runtime(runtime)
    assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
        object_store=runtime.objects, model_client=NoModelCalls(), job_id=job)
    assert_zero_slot_held_for_review(runtime, job, structured=False)


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
def test_image_only_article_finishes_with_readable_source(runtime, provider):
    from hashlib import sha256

    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.source_job_persistence import ensure_article_job

    ensure = automatic_runtime(runtime, provider)
    html = '<a href="/fixture/details"><img src="/fixture/diagram.png"></a>'
    figure = bind_fixture_diagram(runtime, provider, html)
    queued = ensure()
    options = dict(worker_id=uuid4(), registry=runtime.registry, object_store=runtime.objects,
                   model_client=NoModelCalls(), job_id=queued.job_id)
    assert run_article_worker_once(runtime.repo, **options)
    current = runtime.read_current()
    assert current["content_origin"] == "source" and current["availability"] == "available"
    assert current["processing_state"] == "completed" and current["processing_error_code"] is None
    assert current["canonical_revision_id"] is None
    [block] = current["document"]["blocks"]
    assert block["type"] == "image" and block["content_sha256"] == sha256(figure).hexdigest()
    with runtime.repo.connect() as conn:
        job = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s",
                           (queued.job_id,)).fetchone()
        assert job["checkpoint"]["image_only_source"] is True
        assert job["transformation_key"] is None and job["lease_owner"] is None
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 0
    assert ensure_article_job(runtime.repo, runtime.article_id, normalization_version="ordered-article-v1",
                              rewrite_profile_version="full-prose-auto-v1").job_id == queued.job_id
    assert not run_article_worker_once(runtime.repo, **options)
    assert runtime.counters()["source"] == runtime.counters()["asset"] == 1



@pytest.mark.parametrize("point", ["after_source_preserving_candidate_commit", "before_publication"])
def test_server_zero_slot_cap_one_crash_resume_exactly_once(runtime, point):
    job = server_zero_slot_runtime(runtime)
    runtime.pause(point)
    runtime.start_workers(1)
    runtime.await_barrier()
    with runtime.repo.connect() as conn:
        candidate, = conn.execute("SELECT canonical_article_revision_id, status FROM canonical_article_revisions").fetchall()
    assert candidate["status"] == ("validated" if point == "before_publication" else "building")
    runtime.kill_worker()
    runtime.expire_lease(job)
    runtime.barrier = None
    runtime.start_workers(2)
    runtime.await_phase("needs_review")
    runtime.stop_workers()
    saved = assert_zero_slot_held_for_review(runtime, job)
    assert saved["checkpoint"]["candidate_revision_id"] == str(candidate["canonical_article_revision_id"])
    assert saved["max_attempts"] == saved["retry_count"] == 1
    assert saved["lease_token"] == 2


@pytest.mark.parametrize('mutation', ['metadata', 'extra_metadata', 'candidate', 'source_hash', 'source', 'attempt'])
def test_server_zero_slot_publication_rejects_tampering(runtime, mutation):
    from psycopg.types.json import Jsonb
    from autodata_ingestion.article_lifecycle import run_article_job, _live
    from autodata_ingestion.source_job_persistence import claim_source_job
    from autodata_ingestion import article_lifecycle_store as store
    from autodata_ingestion.article_lifecycle_types import digest_json
    job=server_zero_slot_runtime(runtime)
    lease=claim_source_job(runtime.repo, worker_id=uuid4(), job_id=job)
    class Saved(Exception):pass
    def hook(point):
        if point=='after_source_preserving_candidate_commit':raise Saved()
    with pytest.raises(Saved):run_article_job(runtime.repo,lease,registry=runtime.registry,
        object_store=runtime.objects,model_client=NoModelCalls(),hooks=hook)
    lease=_live(runtime.repo,lease);candidate=store.load_candidate(runtime.repo,lease)
    validation=store.validate_saved_candidate(runtime.repo,lease,candidate);assert validation.passed
    store.store_validation(runtime.repo,lease,validation)
    with runtime.repo.connect() as conn:
        if mutation in ('metadata','extra_metadata'):
            metadata=dict(candidate['model_metadata']);metadata['model_calls' if mutation=='metadata' else 'prompt_hash']=1 if mutation=='metadata' else '0'*64
            conn.execute('UPDATE canonical_article_revisions SET model_metadata=%s WHERE canonical_article_revision_id=%s',(Jsonb(metadata),candidate['canonical_article_revision_id']))
        elif mutation=='candidate':
            changed=deepcopy(candidate['canonical_document']);changed['blocks'][0]['text']='Unsupported-99'
            conn.execute('UPDATE canonical_article_revisions SET canonical_document=%s,rewrite_result_hash=%s WHERE canonical_article_revision_id=%s',(Jsonb(changed),digest_json(changed),candidate['canonical_article_revision_id']))
        elif mutation=='source_hash':
            conn.execute('UPDATE canonical_article_revisions SET normalized_source_hash=%s WHERE canonical_article_revision_id=%s',('0'*64,candidate['canonical_article_revision_id']))
        elif mutation=='source':
            changed=deepcopy(candidate['normalized_source_document']);changed['blocks'][0]['text']='Changed heading'
            conn.execute('UPDATE canonical_article_revisions SET normalized_source_document=%s,normalized_source_hash=%s WHERE canonical_article_revision_id=%s',(Jsonb(changed),digest_json(changed),candidate['canonical_article_revision_id']))
        else:
            conn.execute("INSERT INTO canonical_article_rewrite_attempts(rewrite_attempt_id,source_fetch_job_id,lease_token,attempt_number,provider,model,profile_version,prompt_hash,input_hash,status) VALUES (%s,%s,%s,1,'fixture','fixture',%s,%s,%s,'prepared')",(uuid4(),job,lease.token,'full-prose-auto-v1','0'*64,candidate['normalized_source_hash']))
    # A quality hold is also a ValueError. Tampered evidence must fail its
    # binding check before a valid zero-slot draft could reach that hold.
    error = ("SOURCE_PRESERVING_BINDING_INVALID" if mutation in ("metadata", "extra_metadata", "candidate")
             else "source preserving saved evidence binding mismatch")
    with pytest.raises(ValueError, match=f"^{error}$"):
        store.publish_article_revision(runtime.repo, lease, candidate["canonical_article_revision_id"])
    assert runtime.read_current()['content_origin']=='source'
    with runtime.repo.connect() as conn:assert conn.execute('SELECT count(*) AS n FROM publication_events').fetchone()['n']==0
    assert runtime.model.calls==0


def test_server_zero_slot_without_eligible_heading_keeps_source_and_never_calls_model(runtime):
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    job=server_zero_slot_runtime(runtime)
    runtime.servers['bankone'].body('<maintenance_schedule title="½"><operation id="OP-1" name="½"><component id="CP-1" name="½"><notes>Source note.</notes></component></operation></maintenance_schedule>'.encode(),media_type='application/xml')
    assert run_article_worker_once(runtime.repo,worker_id=uuid4(),registry=runtime.registry,
        object_store=runtime.objects,model_client=NoModelCalls(),job_id=job)
    state=runtime.read_current()
    assert state['content_origin']=='source' and state['processing_error_code']=='REWRITE_SOURCE_HEADING_REQUIRED'
    with runtime.repo.connect() as conn:
        assert conn.execute('SELECT count(*) AS n FROM canonical_article_rewrite_attempts').fetchone()['n']==0
        assert conn.execute('SELECT count(*) AS n FROM canonical_article_revisions').fetchone()['n']==0
        assert conn.execute('SELECT count(*) AS n FROM publication_events').fetchone()['n']==0
    assert runtime.model.calls==0



def test_new_article_worker_continuous_spent_before_sql_never_replays_after_window(fresh_database,tmp_path,monkeypatch):
    from contextlib import contextmanager
    from datetime import timedelta
    from lifecycle_support import seed_vehicle
    from autodata_ingestion import new_article_worker as worker
    repo=fresh_database();vehicle=seed_vehicle(repo)
    with new_article_rollout(repo,tmp_path,continuous=True) as state:
        article,job=new_pristine_article(repo,vehicle)
        original=state.reserve
        def spent_then_crash(*args,**kwargs):
            assert original(*args,**kwargs)
            raise RuntimeError('fixture crash before SQL marker')
        with monkeypatch.context() as patch:
            patch.setattr(state,'reserve',spent_then_crash)
            with pytest.raises(RuntimeError,match='before SQL marker'):worker.reserve_next_job(repo,state)
        with repo.connect() as conn:
            before=conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()
            assert before['checkpoint']=={} and before['max_attempts']==3
        later=worker.database_now(repo)+timedelta(hours=25)
        class LaterClock:
            @contextmanager
            def connect(self):
                with repo.connect() as conn:
                    class Connection:
                        def execute(self,query,*args):
                            if query=='SELECT clock_timestamp() AS now':
                                class Clock:
                                    def fetchone(self):return {'now':later}
                                return Clock()
                            return conn.execute(query,*args)
                    yield Connection()
        import os
        with worker.RolloutState(state.directory,source_sha='a'*40,owner_uid=os.getuid(),continuous=True) as reopened:
            assert worker.reserve_next_job(LaterClock(),reopened) is None
            _,newjob=new_pristine_article(repo,vehicle)
            assert worker.reserve_next_job(LaterClock(),reopened)==newjob
            assert [r['job_id'] for r in reopened.read()['reservations']]==[str(job),str(newjob)]
        with repo.connect() as conn:
            assert conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()==before
            assert conn.execute('SELECT count(*) AS n FROM canonical_article_rewrite_attempts').fetchone()['n']==0


def test_new_article_worker_continuous_full_quota_never_changes_pending_job(fresh_database,tmp_path):
    from lifecycle_support import seed_vehicle
    from autodata_ingestion import new_article_worker as worker
    repo=fresh_database();vehicle=seed_vehicle(repo)
    with new_article_rollout(repo,tmp_path,continuous=True) as state:
        _,job=new_pristine_article(repo,vehicle)
        now=worker.database_now(repo)
        for _ in range(10):assert state.reserve(uuid4(),now)
        with repo.connect() as conn:before=conn.execute('SELECT * FROM source_fetch_jobs ORDER BY source_fetch_job_id').fetchall()
        assert worker.reserve_next_job(repo,state) is None
        with repo.connect() as conn:assert conn.execute('SELECT * FROM source_fetch_jobs ORDER BY source_fetch_job_id').fetchall()==before
        assert str(job) not in {r['job_id'] for r in state.read()['reservations']}


def test_new_article_worker_continuous_locked_recheck_rejects_changed_generation(fresh_database,tmp_path):
    from contextlib import contextmanager
    from lifecycle_support import seed_vehicle
    from autodata_ingestion import new_article_worker as worker
    repo=fresh_database();vehicle=seed_vehicle(repo)
    with new_article_rollout(repo,tmp_path,continuous=True) as state:
        article,job=new_pristine_article(repo,vehicle)
        class ChangedAfterSelection:
            @contextmanager
            def connect(self):
                with repo.connect() as conn:
                    class Connection:
                        def execute(self,query,*args):
                            result=conn.execute(query,*args)
                            if 'FOR UPDATE OF j,a SKIP LOCKED' in query:
                                # Change after initial selection under the same real row locks.
                                row=result.fetchone()
                                conn.execute('UPDATE canonical_articles SET request_generation=1 WHERE canonical_article_id=%s',(article,))
                                class Selected:
                                    def fetchone(self):return row
                                return Selected()
                            return result
                    yield Connection()
        assert worker.reserve_next_job(ChangedAfterSelection(),state) is None
        assert state.read()['reservations']==[]
        with repo.connect() as conn:
            row=conn.execute('SELECT max_attempts,checkpoint,retry_count FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(job,)).fetchone()
            assert row=={'max_attempts':3,'checkpoint':{},'retry_count':0}
