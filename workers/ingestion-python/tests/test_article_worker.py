"""Worker dispatch/recovery uses persisted phases and no warm IO."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest
from psycopg.errors import ConnectionTimeout, LockNotAvailable, QueryCanceled, UndefinedTable
from psycopg.types.json import Jsonb
from uuid import uuid4
from lifecycle_support import fresh_database, runtime
from test_source_article_capture import capture_fixture
from test_article_transform import prepare_transform, Model
from autodata_ingestion import article_lifecycle_store as store


def _supervisor_fixture_process(_poll_seconds):
    folder = Path(os.environ["WORKSHOP_ARTICLE_POOL_TEST"])
    (folder / f"child-{os.getpid()}").touch()
    while not (folder / "exit-requested").exists():
        time.sleep(0.01)
    if os.environ.get("WORKSHOP_ARTICLE_POOL_EXIT_ALL") == "1":
        raise SystemExit(7)
    try:
        (folder / "exit-owner").touch(exist_ok=False)
    except FileExistsError:
        time.sleep(30)
    raise SystemExit(7)


@pytest.mark.parametrize("mode", ["signal", "replace_worker", "both_exit"])
def test_article_worker_pool_supervises_and_reaps_children(tmp_path, mode):
    env = dict(os.environ, WORKSHOP_ARTICLE_POOL_TEST=str(tmp_path), AUTODATA_RUNTIME_SERVICE="article-worker")
    env["WORKSHOP_ARTICLE_POOL_EXIT_ALL"] = "1" if mode == "both_exit" else "0"
    env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).parent), *filter(None, sys.path)])
    code = """
from autodata_ingestion import worker
from test_article_worker import _supervisor_fixture_process
worker._article_worker_process = _supervisor_fixture_process
raise SystemExit(worker.article_worker_main(["--poll-seconds", "0.05"]))
"""
    supervisor = subprocess.Popen([sys.executable, "-c", code], env=env)

    def child_ids():
        return {int(child.name.removeprefix("child-")) for child in tmp_path.glob("child-*")}

    def wait_for_children(count):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and supervisor.poll() is None:
            children = child_ids()
            if len(children) >= count:
                return children
            time.sleep(0.02)
        pytest.fail(f"expected {count} worker starts")

    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    try:
        initial = wait_for_children(2)
        if mode != "signal":
            (tmp_path / "exit-requested").touch()
        if mode == "replace_worker":
            started = wait_for_children(3)
            assert sum(alive(pid) for pid in initial) == 1
            assert all(alive(pid) for pid in started - initial)
        if mode != "both_exit":
            supervisor.terminate()
        assert supervisor.wait(timeout=8) == (1 if mode == "both_exit" else 0)
        assert not any(alive(pid) for pid in child_ids())
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait(timeout=5)
        for pid in child_ids():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("arguments", [["--once"], ["--worker-id", str(uuid4())], ["--job-id", str(uuid4())]])
def test_article_worker_pool_rejects_options_for_a_single_worker(arguments):
    from autodata_ingestion.worker import article_worker_main

    with pytest.raises(SystemExit) as error:
        article_worker_main(["--processes", "2", *arguments])
    assert error.value.code == 2


def test_worker_publishes_persisted_source_and_warm_ensure_never_calls_model(fresh_database,capture_fixture):
    from autodata_ingestion.article_lifecycle import run_article_job, run_article_worker_once
    from autodata_ingestion.source_job_persistence import ensure_article_job
    repo=fresh_database();lease,source=prepare_transform(repo,capture_fixture)
    class Counting(Model):
        calls=0
        def complete_json(self,prompt):self.calls+=1;return super().complete_json(prompt)
    model=Counting()
    run_article_job(repo,lease,registry={},object_store=None,model_client=model)
    assert model.calls==1
    state=store.load_article_state(repo,lease.canonical_article_id)
    assert state["content_origin"]=="canonical"
    for _ in range(100):
        result=ensure_article_job(repo,lease.canonical_article_id,normalization_version=lease.normalization_version,rewrite_profile_version=lease.rewrite_profile_version)
        assert result.job_id==lease.job_id and not result.created
        assert store.load_article_state(repo,lease.canonical_article_id)["canonical_revision_id"]==state["canonical_revision_id"]
    assert not run_article_worker_once(repo,worker_id=uuid4(),registry={},object_store=None,model_client=model)
    assert model.calls==1


def test_worker_missing_model_retains_source_with_explicit_review(fresh_database,capture_fixture):
    from autodata_ingestion.article_lifecycle import run_article_job
    repo=fresh_database();lease,source=prepare_transform(repo,capture_fixture)
    run_article_job(repo,lease,registry={},object_store=None,model_client=None)
    state=store.load_article_state(repo,lease.canonical_article_id)
    assert state["content_origin"]=="source" and state["processing_state"]=="needs_review"
    assert state["processing_error_code"]=="MODEL_NOT_CONFIGURED"


def test_worker_resume_after_saved_result_does_not_call_model(fresh_database,capture_fixture):
    from autodata_ingestion.article_lifecycle import run_article_job
    from autodata_ingestion.procedure_rewrite import rewrite_ordered_document
    repo=fresh_database();lease,source=prepare_transform(repo,capture_fixture)
    store.save_normalized_input(repo,lease,source.as_article())
    attempt=store.prepare_rewrite_attempt(repo,lease,source.source_document,context=source.vehicle,model="fixture")
    store.mark_rewrite_dispatched(repo,lease,attempt)
    store.store_rewrite_result(repo,lease,rewrite_ordered_document(source.source_document,client=Model(),context=source.vehicle))
    class Never:
        def complete_json(self,prompt):pytest.fail("durable result recomputed")
    run_article_job(repo,lease,registry={},object_store=None,model_client=Never())
    assert store.load_article_state(repo,lease.canonical_article_id)["content_origin"]=="canonical"


def test_real_s3_sdk_has_bounded_socket_timeouts_and_zero_retries():
    from autodata_ingestion.worker import ArticleObjectStore
    store=ArticleObjectStore(endpoint="127.0.0.1:1",access_key="fixture",secret_key="fixture",bucket="fixture")
    settings=store.client._http.connection_pool_kw
    assert settings["timeout"].connect_timeout==2 and settings["timeout"].read_timeout==5
    assert settings["retries"].total==0 and settings["retries"].read==0


@pytest.mark.parametrize("mode",["failure","delay"])
def test_actual_s3_sdk_failure_and_delayed_response_do_not_retry(mode):
    from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
    from threading import Thread
    from hashlib import sha256
    import time
    from autodata_ingestion.worker import ArticleObjectStore
    from urllib3.exceptions import MaxRetryError
    from minio.error import S3Error
    class Handler(BaseHTTPRequestHandler):
        calls=0
        def log_message(self,*args):pass
        def do_GET(self):
            raw=b'<LocationConstraint xmlns="http://s3.amazonaws.com/doc/2006-03-01/">us-east-1</LocationConstraint>'
            self.send_response(200);self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
        def do_PUT(self):
            Handler.calls+=1
            self.rfile.read(int(self.headers.get("Content-Length",0)))
            if mode=="delay":time.sleep(5.5)
            raw=b'<Error><Code>AccessDenied</Code><Message>fixture failure</Message><Resource>/fixture</Resource><RequestId>fixture</RequestId><HostId>fixture</HostId></Error>'
            self.send_response(403);self.send_header("Content-Type","application/xml");self.send_header("Content-Length",str(len(raw)));self.end_headers()
            try:self.wfile.write(raw)
            except BrokenPipeError:pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        store=ArticleObjectStore(endpoint=f"127.0.0.1:{server.server_port}",access_key="fixture",secret_key="fixture",bucket="fixture")
        payload=b"fixture";digest=sha256(payload).hexdigest();started=time.monotonic()
        with pytest.raises((MaxRetryError,S3Error)):
            store.put_object("sources/"+digest[:16]+"/"+digest,payload,"text/plain")
        elapsed=time.monotonic()-started
        assert Handler.calls==1 and elapsed<7
        if mode=="delay":assert elapsed>=4.5
    finally:server.shutdown();server.server_close();thread.join()


def test_stale_error_recording_does_not_stop_worker_polling(monkeypatch):
    from types import SimpleNamespace
    from autodata_ingestion import article_lifecycle as lifecycle
    from autodata_ingestion.source_job_persistence import LeaseLost
    monkeypatch.setattr(lifecycle,"claim_source_job",lambda *args,**kwargs:SimpleNamespace(kind="article"))
    def expired(*args,**kwargs):raise LeaseLost("lease expired while recording transport error")
    monkeypatch.setattr(lifecycle,"run_article_job",expired)
    assert lifecycle.run_article_worker_once(None,worker_id=uuid4(),registry={},object_store=None,model_client=None)


class FullModel:
    _model = 'fixture'
    calls = 0
    def complete_json(self, prompt):
        import json
        self.calls += 1
        slots = json.loads(prompt)['slots']
        return {'introduction':'This article describes removing the pump.', 'replacements':[
            {**slot,'action':'rewrite','text':slot['text'].replace('Remove','Take off'), 'reason':''} for slot in slots]}


@pytest.mark.parametrize("timeout", [ConnectionTimeout, LockNotAvailable, QueryCanceled])
def test_heartbeat_limits_database_retries_and_redacts_errors(monkeypatch, caplog, timeout):
    from unittest.mock import Mock, call
    from autodata_ingestion import article_lifecycle as lifecycle

    stop = Mock()
    stop.wait.return_value = False
    # The second backoff reaches the deadline. Do not start another database call.
    monkeypatch.setattr(lifecycle, "monotonic", Mock(side_effect=[0, 1, 2, 29.5, 30]))
    renew = Mock(side_effect=timeout("private SQL error"))
    monkeypatch.setattr(lifecycle, "heartbeat_source_job", renew)

    with pytest.raises(timeout):
        lifecycle._renew_lease(None, None, stop)
    assert renew.call_count == 2
    assert stop.wait.call_args_list == [call(1), call(0.5)]
    assert caplog.messages == [f"Workshop lease renewal timed out ({timeout.__name__})"]


@pytest.mark.parametrize("failure", ["lost", "fatal", "stopping"])
def test_heartbeat_stops_on_loss_fatal_error_or_shutdown(monkeypatch, failure):
    from unittest.mock import Mock
    from autodata_ingestion import article_lifecycle as lifecycle

    stop = Mock()
    stop.wait.return_value = failure == "stopping"
    error = {"lost": lifecycle.LeaseLost, "fatal": UndefinedTable, "stopping": ConnectionTimeout}[failure]
    renew = Mock(side_effect=error)
    monkeypatch.setattr(lifecycle, "heartbeat_source_job", renew)

    if failure == "stopping":
        lifecycle._renew_lease(None, None, stop)
        stop.wait.assert_called_once_with(1)
    else:
        with pytest.raises(error):
            lifecycle._renew_lease(None, None, stop)
        stop.wait.assert_not_called()
    renew.assert_called_once()


@pytest.mark.parametrize("timeout", [ConnectionTimeout, LockNotAvailable, QueryCanceled])
@pytest.mark.parametrize("lease_lost", [False, True])
def test_heartbeat_during_rewrite_never_repeats_dispatch(monkeypatch, lease_lost, timeout):
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock, call
    from autodata_ingestion import article_lifecycle as lifecycle, procedure_normalize
    from autodata_ingestion.article_lifecycle_types import NORMALIZATION_VERSION
    from test_article_transform import document

    # Run the real renewal loop synchronously while the worker handles a rewrite.
    stop, lost, thread = Mock(), Event(), Mock()
    stop.wait.side_effect = [False, False, True]
    monkeypatch.setattr(lifecycle, "Event", Mock(side_effect=[stop, lost]))
    monkeypatch.setattr(lifecycle, "Thread", thread)
    renew = Mock(side_effect=[timeout, lifecycle.LeaseLost if lease_lost else True])
    monkeypatch.setattr(lifecycle, "heartbeat_source_job", renew)

    repo = object()
    lease = SimpleNamespace(
        kind="article", source_revision_id=uuid4(), checkpoint={},
        normalization_version=NORMALIZATION_VERSION, rewrite_profile_version="full-prose-review-v1",
    )
    monkeypatch.setattr(lifecycle, "claim_source_job", lambda *a, **kw: lease)
    monkeypatch.setattr(lifecycle, "_live", lambda repo, lease: lease)
    source = document()
    source["blocks"] = source["blocks"][:1]  # The pump removal step handled by FullModel.
    monkeypatch.setattr(procedure_normalize, "normalize_procedure_article",
                        lambda *a, **kw: {"normalized_document": source})
    storage = Mock(spec=store, RewriteStorageError=store.RewriteStorageError)
    storage.load_source_revision.return_value.vehicle = {}
    storage.load_candidate.return_value = None
    monkeypatch.setattr(lifecycle, "store", storage)
    model = FullModel()

    def tick(*args, **kwargs):
        thread.call_args.kwargs["target"]()
        return "attempt"

    if lease_lost:
        storage.prepare_rewrite_attempt.side_effect = tick
    else:
        storage.mark_rewrite_dispatched.side_effect = tick
    assert lifecycle.run_article_worker_once(repo, worker_id=uuid4(), registry={}, object_store=None,
                                             model_client=model)
    assert renew.call_args_list == [call(repo, lease), call(repo, lease)]
    storage.prepare_rewrite_attempt.assert_called_once()
    expected = 0 if lease_lost else 1
    assert storage.mark_rewrite_dispatched.call_count == expected
    assert model.calls == expected
    assert storage.store_rewrite_result.call_count == expected


def prepare_full(repo, fixture, *, provider="bankone", body=None):
    from test_article_source_persistence import prepare
    from dataclasses import replace
    context,lease,captured = prepare(repo,fixture,provider=provider)
    if body is not None:
        from autodata_ingestion.source_article_capture import capture_source_article
        fixture.body(provider,body)
        captured = capture_source_article(context,registry=fixture.registry,object_store=fixture.objects)
    with repo.connect() as conn:
        conn.execute("UPDATE canonical_articles SET target_rewrite_profile_version='full-prose-review-v1' WHERE canonical_article_id=%s", (lease.canonical_article_id,))
        conn.execute("UPDATE source_fetch_jobs SET rewrite_profile_version='full-prose-review-v1' WHERE source_fetch_job_id=%s", (lease.job_id,))
    lease = replace(lease,rewrite_profile_version='full-prose-review-v1')
    revision = store.store_captured_source(repo,lease,captured)
    return replace(lease,source_revision_id=revision),store.load_source_revision(repo,revision)


def test_full_draft_parks_source_and_100_ensures_never_redraft(fresh_database,capture_fixture):
    from autodata_ingestion.article_lifecycle import run_article_job,run_article_worker_once
    from autodata_ingestion.source_job_persistence import ensure_article_job
    repo = fresh_database(); lease,_ = prepare_full(repo,capture_fixture)
    model = FullModel()
    run_article_job(repo,lease,registry={},object_store=None,model_client=model)
    state = store.load_article_state(repo,lease.canonical_article_id)
    assert state['content_origin'] == 'source'
    assert state['processing_state'] == 'needs_review'
    assert state['processing_error_code'] == 'CONTENT_REVIEW_REQUIRED'
    assert model.calls == 1
    for _ in range(100):
        assert not ensure_article_job(repo,lease.canonical_article_id,normalization_version=lease.normalization_version,rewrite_profile_version=lease.rewrite_profile_version).created
        assert not run_article_worker_once(repo,worker_id=uuid4(),registry={},object_store=None,model_client=model)
    with repo.connect() as conn:
        job = conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(lease.job_id,)).fetchone()
        assert job['lease_owner'] is None and job['lease_expires_at'] is None
        assert job['checkpoint']['content_review']['state'] == 'awaiting_review'
        assert conn.execute('SELECT count(*) AS n FROM canonical_article_revisions').fetchone()['n'] == 1
        assert conn.execute('SELECT count(*) AS n FROM canonical_article_rewrite_attempts').fetchone()['n'] == 1
    assert model.calls == 1


def test_full_table_only_draft_still_requires_complete_human_review(fresh_database,capture_fixture):
    from autodata_ingestion.article_lifecycle import run_article_job
    repo = fresh_database()
    lease,_ = prepare_full(repo,capture_fixture,body=b'<table><tr><td>Pump</td><td>10 Nm</td></tr></table>')
    model = FullModel()
    run_article_job(repo,lease,registry={},object_store=None,model_client=model)
    state = store.load_article_state(repo,lease.canonical_article_id)
    assert model.calls == 1
    assert state['content_origin'] == 'source' and state['processing_error_code'] == 'CONTENT_REVIEW_REQUIRED'


def test_full_saved_result_atomically_parks_at_exhausted_delivery_budget(fresh_database,capture_fixture):
    from autodata_ingestion.procedure_rewrite import rewrite_ordered_document
    from autodata_ingestion.source_job_persistence import claim_source_job
    repo = fresh_database();lease,source = prepare_full(repo,capture_fixture)
    store.save_normalized_input(repo,lease,source.as_article())
    attempt = store.prepare_rewrite_attempt(repo,lease,source.source_document,context=source.vehicle,model='fixture')
    store.mark_rewrite_dispatched(repo,lease,attempt)
    with repo.connect() as conn:
        conn.execute('UPDATE source_fetch_jobs SET retry_count=3 WHERE source_fetch_job_id=%s',(lease.job_id,))
    result = rewrite_ordered_document(source.source_document,client=FullModel(),context=source.vehicle,profile_version=lease.rewrite_profile_version)
    revision = store.store_rewrite_result(repo,lease,result)
    # Simulate immediate process loss after the durable model-result commit.
    assert claim_source_job(repo,worker_id=uuid4()) is None
    with repo.connect() as conn:
        job = conn.execute('SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s',(lease.job_id,)).fetchone()
        candidate = conn.execute('SELECT * FROM canonical_article_revisions WHERE canonical_article_revision_id=%s',(revision,)).fetchone()
        assert job['status'] == 'needs_review' and job['retry_count'] == 3
        assert job['error_code'] == 'CONTENT_REVIEW_REQUIRED' and job['lease_owner'] is None
        assert candidate['status'] == 'validated'


@pytest.mark.parametrize('crash_after_save',[False,True])
def test_full_failed_response_preserves_specific_error_and_original_response(fresh_database,capture_fixture,crash_after_save):
    from autodata_ingestion.article_lifecycle import run_article_job,run_article_worker_once
    from autodata_ingestion.source_job_persistence import claim_source_job
    from test_article_source_persistence import InjectedFailure
    class InvalidModel(FullModel):
        def complete_json(self,prompt):
            self.response = super().complete_json(prompt)
            self.response['replacements'][0]['text'] += ' Use 10 Nm.'
            return self.response
    repo = fresh_database();lease,_ = prepare_full(repo,capture_fixture)
    model = InvalidModel()
    def crash(point):
        if point == 'after_model_result_commit':raise InjectedFailure()
    if crash_after_save:
        with pytest.raises(InjectedFailure):
            run_article_job(repo,lease,registry={},object_store=None,model_client=model,hooks=crash)
        with repo.connect() as conn:
            conn.execute("UPDATE source_fetch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE source_fetch_job_id=%s",(lease.job_id,))
        current = claim_source_job(repo,worker_id=uuid4())
        run_article_job(repo,current,registry={},object_store=None,model_client=model)
    else:
        run_article_job(repo,lease,registry={},object_store=None,model_client=model)
    state = store.load_article_state(repo,lease.canonical_article_id)
    assert state['content_origin'] == 'source' and state['processing_state'] == 'needs_review'
    assert state['processing_error_code'] == 'REWRITE_TECHNICAL_MUTATION'
    with repo.connect() as conn:
        attempt = conn.execute('SELECT * FROM canonical_article_rewrite_attempts').fetchone()
        assert attempt['status'] == 'failed' and attempt['error_code'] == state['processing_error_code']
        assert attempt['response'] == model.response
        assert conn.execute('SELECT count(*) AS n FROM canonical_article_rewrite_attempts').fetchone()['n'] == 1
    assert model.calls == 1
    assert not run_article_worker_once(repo,worker_id=uuid4(),registry={},object_store=None,model_client=model)


class AutomaticModel:
    _model = "fixture-auto"

    def __init__(self, *, unchanged=False):
        self.calls = 0
        self.unchanged = unchanged

    def complete_json(self, prompt):
        import json
        self.calls += 1
        slots = json.loads(prompt)["slots"]
        return {"introduction":"This procedure describes removing the pump.", "replacements":[
            {"block_id":s["block_id"], "path":s["path"], "action":"retain" if self.unchanged else "rewrite",
             "text":s["text"] if self.unchanged else s["text"].replace("Remove", "Take off"),
             "reason":"Accurate original wording" if self.unchanged else ""} for s in slots]}


def prepare_automatic(repo, fixture, provider="bankone"):
    from dataclasses import replace
    from test_article_source_persistence import prepare
    context, lease, captured = prepare(repo, fixture, provider)
    with repo.connect() as conn:
        conn.execute("UPDATE canonical_articles SET target_rewrite_profile_version='full-prose-auto-v1' WHERE canonical_article_id=%s", (lease.canonical_article_id,))
        conn.execute("UPDATE source_fetch_jobs SET rewrite_profile_version='full-prose-auto-v1' WHERE source_fetch_job_id=%s", (lease.job_id,))
    lease = replace(lease, rewrite_profile_version="full-prose-auto-v1")
    source_id = store.store_captured_source(repo, lease, captured)
    return replace(lease, source_revision_id=source_id, phase="normalizing"), store.load_source_revision(repo, source_id)


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
def test_automatic_worker_publishes_without_review_and_warm_reads_reuse(fresh_database, capture_fixture, provider):
    from autodata_ingestion.article_lifecycle import run_article_job, run_article_worker_once
    from autodata_ingestion.source_job_persistence import ensure_article_job
    repo = fresh_database(); lease, source = prepare_automatic(repo, capture_fixture, provider)
    model = AutomaticModel()
    run_article_job(repo, lease, registry={}, object_store=None, model_client=model)
    state = store.load_article_state(repo, lease.canonical_article_id)
    assert state["content_origin"] == "canonical" and state["processing_state"] == "completed"
    assert state["review_status"] == "UNREVIEWED" and model.calls == 1
    for _ in range(100):
        assert store.load_article_state(repo, lease.canonical_article_id)["canonical_revision_id"] == state["canonical_revision_id"]
        assert not ensure_article_job(repo, lease.canonical_article_id, normalization_version=lease.normalization_version, rewrite_profile_version=lease.rewrite_profile_version).created
    assert not run_article_worker_once(repo, worker_id=uuid4(), registry={}, object_store=None, model_client=model)
    with repo.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_reviews").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_revisions WHERE status='published'").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM publication_events").fetchone()["n"] == 1
    assert model.calls == 1


def test_automatic_invalid_prose_keeps_source_without_manual_review(fresh_database, capture_fixture):
    from autodata_ingestion.article_lifecycle import run_article_job
    repo = fresh_database(); lease, source = prepare_automatic(repo, capture_fixture)
    run_article_job(repo, lease, registry={}, object_store=None, model_client=AutomaticModel(unchanged=True))
    state = store.load_article_state(repo, lease.canonical_article_id)
    assert state["content_origin"] == "source" and state["canonical_revision_id"] is None
    assert state["processing_error_code"] == "REWRITE_UNCHANGED"
    assert state["processing_state"] == "failed"
    with repo.connect() as conn:
        assert conn.execute("SELECT status FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()["status"] == "dead_letter"


@pytest.mark.parametrize("provider", ["bankone", "banktwo"])
@pytest.mark.parametrize("admitted", [False, True])
def test_automatic_missing_model_parks_without_attempt_and_resumes_exact_job(
    fresh_database, capture_fixture, provider, admitted,
):
    from autodata_ingestion.article_lifecycle import run_article_job, run_article_worker_once
    from autodata_ingestion.source_job_persistence import claim_source_job
    repo = fresh_database(); lease, source = prepare_automatic(repo, capture_fixture, provider)
    run_article_job(repo, lease, registry={}, object_store=None, model_client=None)
    state = store.load_article_state(repo, lease.canonical_article_id)
    assert state["content_origin"] == "source" and state["canonical_revision_id"] is None
    with repo.connect() as conn:
        parked = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()
        assert parked["status"] == "failed" and parked["checkpoint"]["awaiting_model_configuration"] is True
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 0
    for _ in range(3):
        assert not run_article_worker_once(repo, worker_id=uuid4(), registry={}, object_store=None, model_client=None, job_id=lease.job_id)
    if admitted:
        with repo.connect() as conn:
            conn.execute("""
                UPDATE source_fetch_jobs SET checkpoint=checkpoint||%s, max_attempts=1
                WHERE source_fetch_job_id=%s
            """, (Jsonb({"new_article_rollout": {"rollout_id": str(uuid4()), "source_sha": "a"*40,
                "cutoff": "2026-01-01T00:00:00Z", "max_model_attempts": 1}}), lease.job_id))
        assert claim_source_job(repo, worker_id=uuid4(), model_ready=True) is None
        assert claim_source_job(repo, worker_id=uuid4(), model_ready=True, job_id=lease.job_id) is None
        return
    assert claim_source_job(repo, worker_id=uuid4(), model_ready=True, job_id=uuid4()) is None
    model = AutomaticModel()
    assert run_article_worker_once(repo, worker_id=uuid4(), registry={}, object_store=None, model_client=model, job_id=lease.job_id)
    assert model.calls == 1 and store.load_article_state(repo, lease.canonical_article_id)["content_origin"] == "canonical"
    with repo.connect() as conn:
        completed = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()
        assert completed["retry_count"] == parked["retry_count"] and completed["lease_token"] > parked["lease_token"]
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_rewrite_attempts").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM canonical_article_reviews").fetchone()["n"] == 0


@pytest.mark.parametrize("blocked", [None, "source", "generation", "failed", "ambiguous"])
def test_automatic_preexisting_missing_model_terminal_resume_requires_no_attempt_and_current_owner(fresh_database, capture_fixture, blocked):
    from autodata_ingestion.article_lifecycle import run_article_job
    from autodata_ingestion.source_job_persistence import claim_source_job
    repo = fresh_database(); lease, source = prepare_automatic(repo, capture_fixture)
    store.save_normalized_input(repo, lease, source.as_article())
    if blocked in ("failed", "ambiguous"):
        attempt = store.prepare_rewrite_attempt(repo, lease, source.source_document, context=source.vehicle, model="fixture-auto")
        store.record_rewrite_failure(repo, lease, code="MODEL_DELIVERY_AMBIGUOUS", ambiguous=blocked == "ambiguous")
    with repo.connect() as conn:
        conn.execute("UPDATE source_fetch_jobs SET status='dead_letter',error_code='MODEL_NOT_CONFIGURED',retryable=false,retry_count=max_attempts,lease_owner=NULL,lease_expires_at=NULL,heartbeat_at=NULL WHERE source_fetch_job_id=%s", (lease.job_id,))
        if blocked == "source": conn.execute("UPDATE source_fetch_jobs SET source_revision_id=NULL WHERE source_fetch_job_id=%s", (lease.job_id,))
        if blocked == "generation": conn.execute("UPDATE canonical_articles SET request_generation=request_generation+1 WHERE canonical_article_id=%s", (lease.canonical_article_id,))
    assert claim_source_job(repo, worker_id=uuid4(), model_ready=False, job_id=lease.job_id) is None
    resumed = claim_source_job(repo, worker_id=uuid4(), model_ready=True, job_id=lease.job_id)
    if blocked:
        assert resumed is None
    else:
        assert resumed.job_id == lease.job_id
        run_article_job(repo, resumed, registry={}, object_store=None, model_client=AutomaticModel())
        assert store.load_article_state(repo, lease.canonical_article_id)["content_origin"] == "canonical"
        with repo.connect() as conn:
            assert conn.execute("SELECT retry_count FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (lease.job_id,)).fetchone()["retry_count"] == 3


@pytest.fixture
def article_cli(monkeypatch):
    from autodata_ingestion import article_lifecycle, worker

    class Listener:
        autocommit = False

        def execute(self, _):
            pass

        def notifies(self, **_):
            return ()

        def close(self):
            pass

    monkeypatch.setenv("AUTODATA_S3_ENDPOINT", "127.0.0.1:1")
    monkeypatch.setenv("AUTODATA_S3_ACCESS_KEY", "fixture")
    monkeypatch.setenv("AUTODATA_S3_SECRET_KEY", "fixture")
    monkeypatch.setenv("AUTODATA_SOURCE_BUCKET", "fixture")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(worker, "ArticleObjectStore", lambda **_: object())
    monkeypatch.setattr(worker.ArticleRepository, "connect", lambda _: Listener())

    def run(iterate, *args):
        monkeypatch.setattr(article_lifecycle, "run_article_worker_once", iterate)
        return worker.article_worker_main(["--poll-seconds", "0.05", *args])

    return run


@pytest.mark.parametrize("claimed,status", [(True, 0), (False, 1)])
def test_worker_cli_claims_only_the_requested_job(article_cli, monkeypatch, claimed, status):
    from autodata_ingestion import worker

    job = uuid4()
    requests = []

    def iterate(_repo, **kwargs):
        requests.append(kwargs["job_id"])
        return claimed

    def fail_if_polled(_repo):
        pytest.fail("exact CLI worker opened a polling connection")

    monkeypatch.setenv("AUTODATA_RUNTIME_SERVICE", "article-worker")
    monkeypatch.setattr(worker.ArticleRepository, "connect", fail_if_polled)
    assert article_cli(iterate, "--job-id", str(job)) == status
    assert requests == [job]


@pytest.mark.parametrize("reason", ["57014", "55P03", "ConnectionTimeout"])
def test_worker_continues_after_postgres_timeout(article_cli, monkeypatch, capsys, reason):
    from autodata_ingestion import worker
    from psycopg.errors import ConnectionTimeout, lookup

    class CompletedFixture(Exception):
        pass

    failure = ConnectionTimeout if reason == "ConnectionTimeout" else lookup(reason)
    outcomes = iter([failure("private SQL error"), True, CompletedFixture()])
    delays = []
    monkeypatch.setattr(worker.time, "sleep", delays.append)

    def iterate(*args, **kwargs):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with pytest.raises(CompletedFixture):
        article_cli(iterate)
    assert delays == [0.05]
    assert capsys.readouterr().err == f"Article worker database timeout ({reason}). Polling will resume.\n"


@pytest.mark.parametrize("sqlstate,flags", [("42P01", []), ("57014", ["--once"])])
def test_worker_keeps_postgres_errors_visible_for_fatal_or_single_runs(article_cli, sqlstate, flags):
    from psycopg.errors import lookup

    failure = lookup(sqlstate)

    def iterate(*args, **kwargs):
        raise failure("fixture SQL error")

    with pytest.raises(failure):
        article_cli(iterate, *flags)


@pytest.mark.parametrize("import_failure", [None, ModuleNotFoundError, RuntimeError])
def test_worker_loads_pdf_reader_once_when_banktwo_is_idle(article_cli, monkeypatch, import_failure):
    from autodata_ingestion import source_connector_client, worker

    class CompletedFixture(Exception):
        pass

    monkeypatch.setattr(source_connector_client, "source_connector_registry", lambda **_: {"banktwo": object()})
    events = []
    outcomes = iter((True, False, True, False, CompletedFixture()))
    warmups = []

    class DeferredThread:
        def __init__(self, *, target, daemon):
            assert daemon
            self.target = target

        def start(self):
            events.append("warmup started")
            warmups.append(self.target)

    monkeypatch.setattr(worker, "Thread", DeferredThread)

    def iterate(*args, **kwargs):
        events.append("claim")
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def import_reader(module):
        events.append(module)
        if import_failure:
            raise import_failure("fixture import failure")

    monkeypatch.setattr(worker, "import_module", import_reader)
    with pytest.raises(CompletedFixture):
        article_cli(iterate)
    assert events == ["claim", "claim", "warmup started", "claim", "claim", "claim"]
    [warmup] = warmups
    warmup()
    assert events[-1] == "pypdf"


@pytest.mark.parametrize(("providers", "flags"), [({"bankone": object()}, ()), ({"banktwo": object()}, ("--once",))])
def test_worker_skips_pdf_warmup_without_an_idle_banktwo_loop(article_cli, monkeypatch, providers, flags):
    from autodata_ingestion import source_connector_client, worker

    class CompletedFixture(Exception):
        pass

    monkeypatch.setattr(source_connector_client, "source_connector_registry", lambda **_: providers)
    imports = []
    monkeypatch.setattr(worker, "import_module", imports.append)
    outcomes = iter((False, CompletedFixture()))

    def iterate(*args, **kwargs):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    if flags:
        assert article_cli(iterate, *flags) == 0
    else:
        with pytest.raises(CompletedFixture):
            article_cli(iterate)
    assert imports == []


def test_worker_retries_captured_source_after_postgres_rollback(runtime, monkeypatch):
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.procedure_rewrite_auto import PROFILE
    from autodata_ingestion.source_job_persistence import refresh_article_job
    from test_workshop_linked_pdf import FixtureDraft

    body = b"<p>Remove the pump.</p><p>Install the replacement.</p>"
    runtime.servers["bankone"].body(body)
    runtime.reset_counters()
    draft = FixtureDraft(introduction="This procedure covers pump removal and replacement.")
    job = refresh_article_job(
        runtime.repo, runtime.article_id, actor="fixture", reason="source store timeout", rewrite_profile_version=PROFILE,
    )
    persist = store._persist_article_capture
    captured_attempts = []

    def postpone_once(cur, article_id, job_id, generation, captured, **kwargs):
        captured_attempts.append(captured)
        assert cur.execute(
            "SELECT count(*) AS n FROM canonical_article_source_observations WHERE source_fetch_job_id=%s",
            (job_id,),
        ).fetchone()["n"] == 0
        revision = persist(cur, article_id, job_id, generation, captured, **kwargs)
        if len(captured_attempts) == 1:
            cur.execute("SET LOCAL statement_timeout = '5ms'")
            cur.execute("SELECT pg_sleep(0.05)")
        return revision

    monkeypatch.setattr(store, "_persist_article_capture", postpone_once)
    assert run_article_worker_once(runtime.repo, worker_id=uuid4(), registry=runtime.registry,
                                   object_store=runtime.objects, model_client=draft, job_id=job.job_id)
    assert len(captured_attempts) == 2
    assert captured_attempts[0] == captured_attempts[1]
    state = runtime.read_current()
    assert state["content_origin"] == "canonical", runtime.diagnostics()
    assert runtime.counters()["source"] == 1
    assert len(draft.requests) == 1
    with runtime.repo.connect() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM canonical_article_source_observations WHERE source_fetch_job_id=%s",
            (job.job_id,),
        ).fetchone()["n"] == 1
