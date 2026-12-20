"""Replay a retained, vehicle-scoped Banktwo bulletin without fetching new media."""

from hashlib import sha256
from io import BytesIO
import json
from uuid import uuid4

from PIL import Image, ImageDraw
import pytest

from autodata_ingestion import source_article_capture
from autodata_ingestion.article_lifecycle import run_article_worker_once
from autodata_ingestion.article_lifecycle_types import digest_json
from autodata_ingestion.source_revision_reprojection import apply_media_reprojection
from lifecycle_support import fresh_database, runtime
from test_first_draft_recovery_worker import scope_fixture_article
from test_source_revision_reprojection import all_rows


_TITLE = "Power steering service bulletin"
_LINES = (
    "This bulletin describes a noise near the power steering pump during cold starts.",
    "Check the fluid level and inspect the hose connections for evidence of leakage.",
    "Record the inspection results and verify that the noise has been resolved.",
)
_OCR = " ".join(_LINES)


def _install_bulletin(server):
    pages, markup, bindings = [], [], []
    # The opaque resource order must not override the page order in the article.
    for number, (ref, line) in enumerate(zip(("zeta", "alpha", "delta"), _LINES, strict=True), 1):
        with Image.new("RGB", (1272, 1646), "white") as page, BytesIO() as output:
            drawing = ImageDraw.Draw(page)
            drawing.text((80, 72), _TITLE, fill="black", font_size=40)
            drawing.text((80, 196), line, fill="black", font_size=24)
            drawing.text((610, 1540), f"Page {number}", fill="black", font_size=24)
            page.save(output, format="JPEG")
            pages.append(output.getvalue())
        server.body(pages[-1], "image/jpeg", ref=ref, kind="asset")
        url = f"/tsb/{ref}.jpg"
        bindings.append({"source_url": url, "resource_ref": ref})
        markup.append(
            '<div style="text-align:center;margin-bottom:25px;page-break-inside:avoid;">'
            f'<img class="thumbnail" src="{url}" style="width:800px;max-width:90% !important;" alt="Page" />'
            '</div>'
        )
    html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="author" content="Example">'
        '<meta name="description" content="Bulletin"><meta name="viewport" content="width=device-width">'
        f'</head><body>{"".join(markup)}<div style="display:none;">{_OCR}</div></body></html>'
    )
    payload = json.dumps({"_embedded": {"data": {"article": {"content": html}}}}).encode()
    server.body(payload, "application/hal+json", assets=sorted(item["resource_ref"] for item in bindings),
                asset_bindings=bindings)
    return payload, pages


def test_bulletin_replay_preserves_original_pages_and_hides_duplicate_ocr(runtime, monkeypatch):
    from autodata_ingestion.bulletin_page_replay import preview_bulletin_page_replay

    server = runtime.servers["banktwo"]
    server.pages[0]["articles"][0].update(title=_TITLE, category="Technical Service Bulletins")
    scope_fixture_article(runtime)
    with runtime.repo.connect() as conn:
        banktwo = conn.execute("""
            SELECT b.canonical_article_id FROM canonical_articles a
            JOIN canonical_articles b USING(vehicle_configuration_id)
            WHERE a.canonical_article_id=%s AND b.provider_slug='banktwo'
            """, (runtime.article_id,)).fetchone()["canonical_article_id"]
        conn.execute("UPDATE canonical_articles SET target_rewrite_profile_version='technical-prose-v1' "
                     "WHERE canonical_article_id=%s", (banktwo,))
    runtime.article_id = runtime.articles["banktwo"] = banktwo
    payload, pages = _install_bulletin(server)
    with monkeypatch.context() as legacy:
        legacy.setitem(source_article_capture.WORKSHOP_CAPTURE_OPTIONS, "keep_bulletin_pages", False)
        job = runtime.ensure()
        assert run_article_worker_once(
            runtime.repo, worker_id=uuid4(), registry=runtime.registry, object_store=runtime.objects,
            model_client=None, job_id=job.job_id,
        )
    previous = runtime.read_current()
    assert previous["content_origin"] == "source" and _OCR in previous["body"], runtime.diagnostics()
    old_id = previous["source_revision_id"]
    expected = [sha256(page).hexdigest() for page in pages]
    assert [image["content_sha256"] for image in previous["images"]] == expected

    runtime.reset_counters()
    before = all_rows(runtime.repo)
    binding, preview = preview_bulletin_page_replay(runtime.repo, old_id, object_store=runtime.objects)
    assert binding.projection_version == "source-projection-v2"
    assert binding.body_sha256 == sha256(payload).hexdigest()
    assert preview.image_only and preview.source_body == _TITLE
    assert [block["type"] for block in preview.source_document["blocks"]] == ["image"] * len(pages)
    assert [image["content_sha256"] for image in preview.source_images] == expected
    assert all_rows(runtime.repo) == before

    arguments = {
        "object_store": runtime.objects, "bulletin_pages": True, "actor": "fixture",
        "reason": "Restore bulletin pages and remove duplicate hidden search text.",
        "expected_observation_id": binding.source_observation_id,
        "expected_fingerprint": binding.source_fingerprint,
        "expected_body_sha256": binding.body_sha256,
        "expected_document_sha256": digest_json(preview.source_document),
    }
    for name in ("expected_observation_id", "expected_fingerprint", "expected_body_sha256", "expected_document_sha256"):
        invalid = uuid4() if name == "expected_observation_id" else "0" * 64
        with pytest.raises(ValueError, match="PREVIEW_BINDING_MISMATCH"):
            apply_media_reprojection(runtime.repo, runtime.article_id, old_id, **{**arguments, name: invalid})
    assert all_rows(runtime.repo) == before

    result = apply_media_reprojection(runtime.repo, runtime.article_id, old_id, **arguments)
    current = runtime.read_current()
    assert result["status"] == "applied"
    assert str(current["source_revision_id"]) == result["source_revision_id"] != str(old_id)
    assert current["content_origin"] == "source" and current["availability"] == "available"
    assert current["processing_state"] == "needs_review"
    assert current["processing_error_code"] == "SOURCE_ONLY_REPROJECTION"
    assert current["body"] == _TITLE and current["document"] == preview.source_document
    assert all(line not in json.dumps(current["document"]) for line in _LINES)
    assert current["images"] == preview.source_images
    for image, original, page in zip(current["images"], previous["images"], pages, strict=True):
        assert image["storage_key"] == original["storage_key"]
        assert runtime.objects.get_object(image["storage_key"], max_bytes=1 << 20) == page

    after = all_rows(runtime.repo)
    [original] = before["canonical_article_source_revisions"]
    assert original in after["canonical_article_source_revisions"]
    [audit] = [row["checkpoint"] for row in after["source_fetch_jobs"] if row["source_fetch_job_id"] == current["job_id"]]
    assert audit["bulletin_page_reprojection"] is True
    assert audit["original_source_observation_id"] == str(binding.source_observation_id)
    repeated = apply_media_reprojection(runtime.repo, runtime.article_id, old_id, **arguments)
    assert repeated == {**result, "status": "already_applied"}
    assert all_rows(runtime.repo) == after
    for table in ("source_snapshots", "source_artifacts", "canonical_article_revisions", "publication_events"):
        assert before[table] == after[table]
    assert runtime.counters() == {"source": 0, "asset": 0, "model": 0, "schedule": 1}
