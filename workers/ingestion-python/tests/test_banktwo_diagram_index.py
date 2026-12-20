"""Only bank-bound catalog diagram indexes may enqueue their immediate sheets."""

from hashlib import sha256
import json
from uuid import uuid4

import pytest

from autodata_ingestion import new_article_worker as worker
from autodata_ingestion.article_lifecycle_types import ArticleKey, SourceArticleContext
from autodata_ingestion.banktwo_authored_article_links import banktwo_inline_article_links
from autodata_ingestion.source_article_capture import WORKSHOP_CAPTURE_OPTIONS, capture_source_article
from autodata_ingestion.source_connector_client import SourceConnectorError, SourceEnvelopeV1
from lifecycle_support import fresh_database, runtime


_CAR = "/api/v1/content/carids/12345"
_PARENT = _CAR + "/components/773/MODULE/01/SYSTEM/11222"
_LOCATOR = "https://fixture.invalid/v1/content/carids/12345/resource?path=" + _PARENT
_TITLE = "Transmission circuitry"
_DESCRIPTOR = {"title": _TITLE, "category": "Diagrams", "resource_ref": "body", "opaque_ref": "sheet-list"}
_ID = "<div>Document ID: 0123456</div>"


def _sheet(number):
    return f'<p> <b>Figure {number}: </b> <a href="{_CAR}/guid/sheet-{number}">Diagram {number}</a> </p>'


def _body(html, car_id=12345):
    return json.dumps({
        "car": {"id": car_id}, "title": _TITLE,
        "_embedded": {"data": {"article": {"title": _TITLE, "content": html}}},
    }).encode()


def _capture(html, *, locator=_LOCATOR, car_id=12345, category="Diagrams"):
    raw = _body(html, car_id)
    key = ArticleKey("banktwo", uuid4(), uuid4(), "vehicle:fixture", "sheet-list")
    context = SourceArticleContext(key, {"region": "US"}, dict(_DESCRIPTOR, category=category),
                                   uuid4(), uuid4(), ("fixture-evidence",))

    class Fixture:
        provider = "banktwo"

        def read_resource(self, ref, *, timeout):
            assert ref == "body"
            return SourceEnvelopeV1(
                str(uuid4()), "banktwo", "fixture", "2026-11-01T15:00:00Z", locator,
                {"sha256": sha256(raw).hexdigest(), "media_type": "application/hal+json", "kind": "article"},
                raw_resource=raw,
            )

        def put_object(self, key, payload, media_type):
            assert payload == raw

    return capture_source_article(context, registry={"banktwo": Fixture()}, object_store=Fixture(), **WORKSHOP_CAPTURE_OPTIONS)


@pytest.mark.parametrize("optional", ["", _ID])
def test_exact_index_keeps_distinct_reader_slots(optional):
    html = "<html><head></head><body>" + optional + _sheet(1) + _sheet(2) + "</body></html>"
    captured = _capture(html)
    assert captured.reference_only
    assert captured.diagram_index_paths == tuple(
        sha256(f"{_CAR}/guid/sheet-{i}".encode()).hexdigest() for i in (1, 2)
    )
    bindings = [{"source_id_sha256": digest, "target_ref_sha256": str(index) * 64}
                for index, digest in enumerate(captured.diagram_index_paths, start=1)]
    doc = captured.source_document
    slots = banktwo_inline_article_links(html, bindings, doc, doc)
    assert [slot["label"] for slot in slots] == ["Diagram 1", "Diagram 2"]
    assert [slot["block_id"] for slot in slots] == [block["block_id"] for block in doc["blocks"][-2:]]
    assert "/guid/" not in repr(doc)


@pytest.mark.parametrize("html,options", [
    (_sheet(1) + "<p>Inspect the harness before removal.</p>", {}),
    (_sheet(1) + "<p>Document ID: connector</p>", {}),
    (_ID + _ID + _sheet(1), {}),
    (_sheet(1), {"category": "Removal"}),
    (_sheet(1), {"car_id": 23456}),
    (_sheet(1), {"locator": _LOCATOR.replace("12345", "23456", 1)}),
    (_sheet(1), {"locator": _LOCATOR.replace(_PARENT, _CAR + "/guid/parent")}),
    (_sheet(1).replace("12345", "23456"), {}),
    (_sheet(1).replace("Figure 1:", "Refer to Figure 1:"), {}),
    (_sheet(1).replace("</p>", " and open the cover.</p>"), {}),
    (_sheet(1).replace("<a ", "<a hidden "), {}),
    (_sheet(1).replace("sheet-1", "sheet-1?other"), {}),
    (_sheet(1) + _sheet(2).replace("sheet-2", "sheet-1"), {}),
    (_sheet(1) + _sheet(2).replace("Figure 2:", "Figure 1:"), {}),
    ("".join(_sheet(i) for i in range(1, 6)), {}),
])
def test_no_expansion_for_unproven_or_mixed_articles(html, options):
    result = _capture(html, **options)
    assert not result.reference_only and not result.diagram_index_paths


@pytest.mark.parametrize("query", [
    "locale%3Den_US",
    "region%3DUS%26locale%3Den_US",
])
def test_localized_component_index_retains_exact_vehicle_and_slots(query):
    html = _ID + _sheet(1) + _sheet(2)
    reference = _capture(html)
    localized = _capture(html, locator=_LOCATOR + "&sourceQuery=" + query)
    assert localized.reference_only
    assert localized.diagram_index_paths == reference.diagram_index_paths
    assert len(localized.diagram_index_paths) == 2


@pytest.mark.parametrize("query", [
    "sourceQuery=locale%3D", "sourceQuery=locale%3Den%26locale%3Dfr",
    "sourceQuery=locale%3Den&sourceQuery=locale%3Dfr", "sourceQuery=region%3DUS%26path%3Devil",
    "sourceQuery=locale%3D..%2Fother", "sourceQuery=locale%3Den%26", "sourceQuery=locale",
    "sourceQuery=region%3D" + "a" * 33, "binary=1", "path=" + _PARENT,
])
def test_ambiguous_resource_filters_do_not_expand(query):
    captured = _capture(_sheet(1), locator=_LOCATOR + "&" + query)
    assert not captured.reference_only and not captured.diagram_index_paths


def test_lookup_429_uses_the_same_bounded_cooldown_as_resource_reads():
    from contextlib import nullcontext

    queries = []
    job_id = uuid4()

    class Repo:
        def connect(self):
            return nullcontext(self)

        def execute(self, query, args):
            queries.append((query, args))
            return self

        def fetchone(self):
            return {"allowed": True}

    class Limited:
        provider = "banktwo"

        def resolve_authored_guid_article(self, *args, **kwargs):
            raise SourceConnectorError("RATE_LIMITED", status=429, retry_after_seconds=2000)

    connector = worker._CooldownConnector(Limited(), Repo(), job_id)
    with pytest.raises(SourceConnectorError, match="rate_limited"):
        connector.resolve_authored_guid_article("vehicle", "parent", timeout=1)
    assert "source_cooldown_until" in queries[0][0]
    assert "source_cooldown_until" in queries[1][0]
    assert queries[1][1] == (900, job_id)


def test_continuous_index_is_readable_and_queues_pristine_children_once(runtime, tmp_path):
    from autodata_ingestion.article_lifecycle import run_article_worker_once
    from autodata_ingestion.catalog_coverage import ensure_article_catalog_jobs
    from autodata_ingestion.source_job_persistence import ensure_article_job
    from lifecycle_support import seed_configuration
    from test_article_lifecycle_integration import new_article_rollout

    repo = runtime.repo
    configuration = seed_configuration(repo, runtime.vehicle)
    with repo.connect() as conn:
        conn.execute("UPDATE vehicle_configurations SET trim='Fixture' WHERE vehicle_configuration_id=%s", (configuration,))
    supplier = runtime.servers["banktwo"]
    supplier.pages = [{"complete": True, "articles": [_DESCRIPTOR]}]
    ensure_article_catalog_jobs(repo, vehicle_id=runtime.vehicle, vehicle_configuration_id=configuration)
    for _ in range(2):
        assert run_article_worker_once(repo, worker_id=uuid4(), registry=runtime.registry,
                                       object_store=runtime.objects, model_client=None)
    with repo.connect() as conn:
        parent = conn.execute("""SELECT canonical_article_id FROM canonical_articles
            WHERE provider_slug='banktwo' AND vehicle_configuration_id=%s""", (configuration,)).fetchone()
    article_id = parent["canonical_article_id"]
    html = _ID + _sheet(1) + _sheet(2)
    supplier.body(_body(html), "application/hal+json")
    respond = supplier.response
    looked_up = []

    def serve(path, request_payload=None):
        if path.endswith("/article-search"):
            assert request_payload["markup_sha256"] == sha256(html.encode()).hexdigest()
            looked_up.append(request_payload["authored_path_sha256"])
            ref = f"sheet-{len(looked_up)}"
            return 200, supplier.envelope(complete=True, articles=[
                {"opaque_ref": ref, "resource_ref": ref, "title": f"Diagram {len(looked_up)}"},
            ])
        status, response = respond(path, request_payload)
        if status == 200 and "/resources/" in path:
            response["source_locator"] = _LOCATOR + "&sourceQuery=locale%3Den_US"
        return status, response

    supplier.response = serve
    with new_article_rollout(repo, tmp_path, continuous=True) as state:
        job = ensure_article_job(repo, article_id, normalization_version="ordered-article-v1",
                                 rewrite_profile_version="full-prose-auto-v1")
        assert worker._reserve_next_article(repo, state, providers=["banktwo"]) == (job.job_id, "banktwo")
        assert worker._dispatch_reserved_job(
            repo, state, job.job_id, worker_id=uuid4(), registry=runtime.registry,
            object_store=runtime.objects, model_client=None, provider="banktwo",
        )
        assert len(state.read()["reservations"]) == 1
    worker._register_diagram_index(repo, job.job_id, runtime.registry["banktwo"], runtime.objects, None)
    assert len(looked_up) == 2
    with repo.connect() as conn:
        saved = conn.execute("SELECT * FROM source_fetch_jobs WHERE source_fetch_job_id=%s", (job.job_id,)).fetchone()
        assert saved["status"] == "completed" and saved["checkpoint"]["reference_only_source"]
        assert saved["checkpoint"]["diagram_registration"] == {"status": "complete", "registered": 2}
        assert saved["checkpoint"]["diagram_index_paths"] == looked_up
        assert not conn.execute("SELECT 1 FROM canonical_article_rewrite_attempts").fetchone()
        view = conn.execute("SELECT * FROM catalog_article_current WHERE canonical_article_id=%s", (article_id,)).fetchone()
        assert (view["availability"], view["content_origin"]) == ("available", "source")
        children = conn.execute("""SELECT j.status,j.phase,j.checkpoint,r.inline_slots
            FROM banktwo_authored_article_referrals r
            JOIN canonical_articles a ON a.canonical_article_id=r.target_article_id
            JOIN source_fetch_jobs j ON j.source_fetch_job_id=a.current_job_id
            WHERE r.parent_article_id=%s AND r.parent_source_revision_id=%s""",
                                (article_id, saved["source_revision_id"])).fetchall()
        assert len(children) == 2
        for child in children:
            assert len(child["inline_slots"]) == 1
            assert (child["status"], child["phase"], child["checkpoint"]) == ("pending", "queued", {})
