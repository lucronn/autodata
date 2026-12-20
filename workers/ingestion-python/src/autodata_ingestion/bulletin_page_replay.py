"""Rebuild scanned bulletin pages from an immutable Banktwo observation."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic

from psycopg.rows import dict_row

from .article_document import validate_ordered_document
from .banktwo_bulletin_pages import BULLETIN_PAGES_LAYOUT
from .source_article_capture import project_document
from .source_media_replay import (
    _asset_inventory, _capture_retained_layout, _read_objects, _validate_retained_layout_binding,
    load_media_replay_binding, media_replay_document_hash,
)


def validate_bulletin_page_replay(binding, captured):
    _validate_retained_layout_binding(binding, captured, {"banktwo_bulletin_pages": BULLETIN_PAGES_LAYOUT})
    document = captured.source_document
    if (binding.context.key.provider != "banktwo" or not captured.image_only
            or captured.source_body != binding.context.descriptor["title"].strip()
            or captured.source_steps or validate_ordered_document(document, strict=True)
            or any(block.get("type") != "image" for block in document["blocks"])):
        raise ValueError("SOURCE_BULLETIN_PAGE_REPLAY_INVALID")
    # Preserve the verified page sequence, including every original placement.
    original = [block["content_sha256"] for block in binding.source_document["blocks"] if block["type"] == "image"]
    projected = [block["content_sha256"] for block in document["blocks"]]
    if (not original or original != projected or project_document(document)[2] != captured.source_images
            or _asset_inventory(captured.source_images, binding.resource_provenance) != binding._source_assets):
        raise ValueError("SOURCE_BULLETIN_PAGE_REPLAY_DRIFT")


def _replay(repo, source_revision_id, object_store, deadline):
    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise ValueError("SOURCE_MEDIA_REPLAY_DEADLINE")
        return seconds

    with repo.connect() as conn, conn.cursor(row_factory=dict_row) as cur:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        binding = load_media_replay_binding(cur, source_revision_id)
    if binding.context.key.provider != "banktwo" or binding.resource_manifest[0]["media_type"] != "application/hal+json":
        raise ValueError("SOURCE_MEDIA_REPLAY_UNSUPPORTED")
    objects = _read_objects(binding, object_store, remaining)
    original = _capture_retained_layout(binding, objects, remaining)
    if (media_replay_document_hash(original) != binding.source_document_hash
            or original.source_fingerprint != binding.source_fingerprint
            or tuple(original.resource_provenance) != binding.resource_provenance):
        raise ValueError("SOURCE_BULLETIN_PAGE_BASELINE_CHANGED")
    captured = _capture_retained_layout(binding, objects, remaining, keep_bulletin_pages=True)
    validate_bulletin_page_replay(binding, captured)
    remaining()
    return binding, captured


def preview_bulletin_page_replay(repo, source_revision_id, *, object_store):
    """Verify both projections within the existing 30-second replay budget."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(_replay, repo, source_revision_id, object_store, monotonic() + 30).result(timeout=30)
    except TimeoutError:
        raise ValueError("SOURCE_MEDIA_REPLAY_DEADLINE") from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
