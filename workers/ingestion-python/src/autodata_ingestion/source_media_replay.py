"""Bounded, read-only replay of article media from retained source observations."""

from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
import json
import math
import re
from time import monotonic
from uuid import UUID

from psycopg.rows import dict_row

from .article_document import has_only_list_ordinal_additions, validate_ordered_document
from .article_lifecycle_store import _remap_snapshot_references
from .article_lifecycle_types import (
    ArticleKey,
    BANKTWO_LIST_NOTICE_LAYOUT,
    CapturedSource,
    HTML_INLINE_ARTICLE_LINK_LAYOUT,
    HTML_SECTION_TITLE_LAYOUT,
    HTML_TABLE_CAPTION_LAYOUT,
    HTML_TABLE_LIST_LAYOUT,
    LEADING_DECIMAL_LAYOUT,
    RETAINED_MEDIA_REPLAY_MAX_BYTES,
    SourceArticleContext,
    article_id,
    digest_json,
    validate_ref,
)
from .source_article_capture import (
    DISPLAYABLE_RASTER_MEDIA,
    capture_source_article,
    project_document,
    snapshot_id,
)
from .source_connector_client import (
    SourceConnectorError,
    SourceEnvelopeV1,
    _safe_locator,
    _valid_article_link_bindings,
    _valid_asset_bindings,
)
from .svg_rasterization import RASTERIZER_VERSION, SUPPORTED_RASTERIZER_VERSIONS

MEDIA_REPLAY_SOURCE_VERSIONS = frozenset({"source-projection-v1", "source-projection-v2"})
MEDIA_REPLAY_PROJECTION_VERSION = "source-projection-v3"
ORDINAL_REPLAY_PROJECTION_VERSION = "source-projection-v4"

_MAX_OBJECT_BYTES = 1024 * 1024  # Retained article body limit.
_MAX_TOTAL_BYTES = RETAINED_MEDIA_REPLAY_MAX_BYTES
_MAX_RESOURCES = 32
_BODY_MEDIA = frozenset({"text/html", "application/json", "application/hal+json", "application/pdf"})
_REVERSED_HTML_LIST = re.compile(r"<ol\b[^>]*\breversed\b", re.IGNORECASE)
_MANIFEST_FIELDS = frozenset({"role", "opaque_ref", "sha256", "media_type"})
_DERIVATION_FIELDS = frozenset({"derived_from_sha256", "derivation_version"})
_PROVENANCE_FIELDS = _MANIFEST_FIELDS | {
    "provider", "object_key", "source_snapshot_id", "source_revision",
    "request_id", "fetched_at", "locator",
}
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class _Snapshot:
    id: UUID
    digest: str
    object_key: str
    takedown_status: str
    artifact_digest: str | None
    artifact_key: str | None
    media_type: str | None
    extraction_status: str | None


@dataclass(frozen=True)
class MediaReplayBinding:
    """Retained identity and original rights used for preview and locked apply."""

    canonical_article_id: UUID
    source_revision_id: UUID
    source_observation_id: UUID
    projection_version: str
    source_fingerprint: str
    body_sha256: str
    body_source_snapshot_id: UUID
    context: SourceArticleContext
    resource_manifest: tuple[dict, ...]
    resource_provenance: tuple[dict, ...]
    evidence_manifest: tuple[dict, ...]
    source_document_hash: str
    source_document: dict
    _source_assets: Counter
    captured_at: datetime
    snapshots: tuple[_Snapshot, ...]


def media_replay_document_hash(captured: CapturedSource) -> str:
    return digest_json(captured.source_document)


def _key(digest: str) -> str:
    return "sources/" + digest[:16] + "/" + digest


def _rows(value):
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    return tuple(value)


def _uuid(value):
    try:
        return value if isinstance(value, UUID) else UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH") from None


def _source_ref(value, limit=2048):
    try:
        validate_ref(value, limit)
    except ValueError:
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH") from None
    return value


def _context(row) -> SourceArticleContext:
    saved = row["captured_context"]
    if (not isinstance(saved, dict) or set(saved) != {"vehicle", "descriptor", "evidence_ids"}
            or not isinstance(saved["vehicle"], dict) or not isinstance(saved["descriptor"], dict)
            or not isinstance(saved["evidence_ids"], list)
            or any(not isinstance(item, str) or not item for item in saved["evidence_ids"])):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    try:
        key = ArticleKey(
            row["provider_slug"], row["vehicle_id"], row["vehicle_configuration_id"],
            row["source_vehicle_ref"], row["source_article_ref"],
        )
    except ValueError:
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH") from None
    if article_id(key) != row["canonical_article_id"]:
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    return SourceArticleContext(
        key, saved["vehicle"], saved["descriptor"], row["descriptor_source_snapshot_id"],
        row["resolution_source_snapshot_id"], tuple(saved["evidence_ids"]),
    )


_BANKTWO_LIST_START_LAYOUTS = {
    "banktwo_list_notice_layout": (BANKTWO_LIST_NOTICE_LAYOUT, "keep_banktwo_list_notices"),
    "html_section_title_layout": (HTML_SECTION_TITLE_LAYOUT, "keep_html_section_titles"),
    "html_table_caption_layout": (HTML_TABLE_CAPTION_LAYOUT, "keep_html_table_captions"),
    "html_table_list_layout": (HTML_TABLE_LIST_LAYOUT, "keep_html_table_lists"),
}


def _resource_binding(row, context, manifest, provenance, *, ordinals, table_spans=False, positioned_labels=False,
                      banktwo_list_starts=False):
    minimum_resources = 1 if ordinals or table_spans else 2
    # Existing Banktwo procedures can bind many illustrations. The aggregate
    # byte limit and per-resource verification still apply.
    maximum_resources = 64 if banktwo_list_starts else _MAX_RESOURCES
    supported_statuses = {"readable", "partial"} if table_spans else {"readable"}
    if row["projection_status"] not in supported_statuses or not minimum_resources <= len(manifest) <= maximum_resources:
        raise ValueError("SOURCE_MEDIA_REPLAY_UNSUPPORTED")
    if len(provenance) != len(manifest):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    body_ref = _source_ref(context.descriptor.get("resource_ref") or context.descriptor.get("body_resource_ref"))
    if context.descriptor.get("labor_resource_ref"):
        raise ValueError("SOURCE_MEDIA_REPLAY_UNSUPPORTED")
    references = set()
    snapshots = set()
    for index, (entry, owner) in enumerate(zip(manifest, provenance, strict=True)):
        role, mime = entry.get("role"), entry.get("media_type")
        if table_spans and index:
            # The topology replay can retain known missing assets unchanged.
            # It never adds, fetches, or promotes a media resource.
            ref = _source_ref(entry.get("opaque_ref"))
            code = entry.get("failure_code")
            if (row["projection_status"] != "partial" or role != "asset" or ref in references
                    or set(entry) != {"role", "opaque_ref", "failure_code"}
                    or not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code)
                    or owner != dict(entry, provider=context.key.provider)):
                raise ValueError("SOURCE_TABLE_REPLAY_UNSUPPORTED_ASSET")
            references.add(ref)
            continue
        original = manifest[index - 1] if index and manifest[index - 1]["role"] == "asset_original" else None
        entry_fields = _MANIFEST_FIELDS
        expected_fields = _PROVENANCE_FIELDS
        if index == 0:
            supported = role == "body" and isinstance(mime, str) and mime in _BODY_MEDIA
            if positioned_labels:
                supported = supported and context.key.provider == "banktwo" and mime in {"text/html", "application/hal+json"}
                if entry.get("leading_decimal_layout") == LEADING_DECIMAL_LAYOUT:
                    entry_fields |= {"leading_decimal_layout"}
                    expected_fields |= {"leading_decimal_layout"}
            if banktwo_list_starts:
                supported = supported and context.key.provider == "banktwo" and mime in {"text/html", "application/hal+json"}
                for layout, (version, _) in _BANKTWO_LIST_START_LAYOUTS.items():
                    if entry.get(layout) == version:
                        entry_fields |= {layout}
                        expected_fields |= {layout}
            if table_spans:
                supported = supported and mime == "text/html" and "asset_bindings" not in owner
            if "asset_bindings" in owner:
                expected_fields = expected_fields | {"asset_bindings"}
            if "article_link_bindings" in entry:
                entry_fields = entry_fields | {"article_link_bindings"}
                expected_fields = expected_fields | {"article_link_bindings"}
                supported = (
                    supported and mime == "text/html" and context.key.provider == "bankone"
                    and _valid_article_link_bindings(entry["article_link_bindings"])
                )
            if entry.get("html_inline_article_link_layout") == HTML_INLINE_ARTICLE_LINK_LAYOUT:
                entry_fields |= {"html_inline_article_link_layout"}
                expected_fields |= {"html_inline_article_link_layout"}
                supported = supported and bool(entry.get("article_link_bindings"))
        elif original is not None:
            supported = (
                role == "asset" and mime == "image/png"
                and entry.get("derivation_version") in SUPPORTED_RASTERIZER_VERSIONS
            )
            entry_fields = entry_fields | _DERIVATION_FIELDS
            expected_fields = expected_fields | _DERIVATION_FIELDS
        elif role == "asset_original":
            supported = mime == "image/svg+xml" and index + 1 < len(manifest)
        else:
            supported = role in ("asset", "embedded_asset") and isinstance(mime, str) and mime in DISPLAYABLE_RASTER_MEDIA
        if not supported or set(entry) != entry_fields:
            raise ValueError("SOURCE_MEDIA_REPLAY_UNSUPPORTED")
        if (set(owner) != expected_fields or owner.get("provider") != context.key.provider
                or any(owner.get(key) != entry[key] for key in entry_fields)):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")

        ref = _source_ref(entry["opaque_ref"])
        digest = entry["sha256"]
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
        if owner["object_key"] != _key(digest):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
        if original is None:
            if ref in references:
                raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
            references.add(ref)
        elif (
            ref != original["opaque_ref"]
            or digest == original["sha256"]
            or entry["derived_from_sha256"] != original["sha256"]
            or any(
                owner[key] != provenance[index - 1][key]
                for key in ("source_revision", "request_id", "fetched_at", "locator")
            )
        ):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
        source_snapshot_id = _uuid(owner["source_snapshot_id"])
        snapshots.add(source_snapshot_id)
        _uuid(owner["request_id"])
        _source_ref(owner["source_revision"], 256)
        if not _safe_locator(_source_ref(owner["locator"])):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
        try:
            if datetime.fromisoformat(owner["fetched_at"]).utcoffset() is None:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH") from None

        if role == "body" and (
            source_snapshot_id != row["body_source_snapshot_id"] or ref != body_ref
            or owner["source_revision"] != row["body_provider_revision"]
        ):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
        if role == "embedded_asset":
            if ref != "embedded:" + manifest[0]["sha256"] + ":" + digest:
                raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
            if any(owner[key] != provenance[0][key] for key in ("source_revision", "request_id", "fetched_at", "locator")):
                raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")

    direct_refs = [entry["opaque_ref"] for entry in manifest if entry["role"] == "asset"]
    declared_refs = context.descriptor.get("asset_resource_refs", [])
    if not isinstance(declared_refs, list) or any(
        not isinstance(ref, str) or ref not in direct_refs for ref in declared_refs
    ):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    bindings = provenance[0].get("asset_bindings")
    if "asset_bindings" in provenance[0] and not _valid_asset_bindings(bindings, direct_refs):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    if _replay_fingerprint(context, manifest, bindings) != row["source_fingerprint"]:
        raise ValueError("SOURCE_MEDIA_REPLAY_FINGERPRINT_MISMATCH")
    return snapshots


def _replay_fingerprint(context, manifest, bindings=None):
    body = manifest[0]
    fingerprint = {
        "provider": context.key.provider,
        "body_ref": body["opaque_ref"],
        "body_sha256": body["sha256"],
        "body_media_type": body["media_type"],
        "resource_manifest": manifest,
    }
    if bindings:
        fingerprint["asset_bindings"] = sorted(bindings, key=lambda item: item["source_url"])
    return digest_json(fingerprint)


def _load_snapshots(cur, ids, *, resource_ids, lock):
    snapshot_sql = """
        SELECT s.source_snapshot_id, s.content_sha256, s.object_key, s.takedown_status
        FROM source_snapshots s
        WHERE s.source_snapshot_id = ANY(%s)
        ORDER BY s.source_snapshot_id"""
    if lock:
        snapshot_sql += " FOR SHARE OF s"
    rows = cur.execute(snapshot_sql, (sorted(ids),)).fetchall()
    artifact_sql = """
        SELECT a.source_snapshot_id, a.content_sha256, a.object_key, a.media_type, a.extraction_status
        FROM source_artifacts a
        WHERE a.source_snapshot_id = ANY(%s)
        ORDER BY a.source_snapshot_id"""
    if lock:
        artifact_sql += " FOR SHARE OF a"
    artifacts = {
        row["source_snapshot_id"]: row
        for row in cur.execute(artifact_sql, (sorted(resource_ids),)).fetchall()
    }
    snapshots = []
    for row in rows:
        snapshot = row["source_snapshot_id"]
        artifact = artifacts.get(snapshot, {})
        snapshots.append(_Snapshot(
            snapshot, row["content_sha256"], row["object_key"], row["takedown_status"],
            artifact.get("content_sha256"), artifact.get("object_key"), artifact.get("media_type"),
            artifact.get("extraction_status"),
        ))
    if len(snapshots) != len(ids) or {snapshot.id for snapshot in snapshots} != ids:
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    if any(snapshot.takedown_status != "active" for snapshot in snapshots):
        raise ValueError("SOURCE_MEDIA_REPLAY_WITHDRAWN")
    if any(snapshot.extraction_status == "quarantined" for snapshot in snapshots):
        raise ValueError("SOURCE_MEDIA_REPLAY_QUARANTINED")
    return tuple(snapshots)


def _check_review_quarantine(cur, snapshot_ids, *, lock):
    review_sql = """
        SELECT q.status
        FROM source_review_items q
        WHERE q.item_kind = 'quarantine' AND q.source_snapshot_ids ?| %s::text[]
        ORDER BY q.source_review_item_id"""
    if lock:
        review_sql += " FOR SHARE OF q"
    reviews = cur.execute(review_sql, (sorted(map(str, snapshot_ids)),)).fetchall()
    if any(review["status"] != "approved" for review in reviews):
        raise ValueError("SOURCE_MEDIA_REPLAY_QUARANTINED")


def _asset_inventory(images, provenance):
    if not isinstance(images, (tuple, list)):
        raise ValueError("SOURCE_MEDIA_REPLAY_ASSET_DRIFT")
    allowed = {
        (row["sha256"], row["object_key"], row["media_type"])
        for row in provenance if row["role"] in ("asset", "embedded_asset")
    }
    counter = Counter()
    for image in images:
        if not isinstance(image, dict) or image.get("status") != "available":
            raise ValueError("SOURCE_MEDIA_REPLAY_ASSET_DRIFT")
        asset = tuple(image.get(field) for field in ("content_sha256", "storage_key", "media_type"))
        if not all(isinstance(value, str) for value in asset) or asset not in allowed:
            raise ValueError("SOURCE_MEDIA_REPLAY_ASSET_DRIFT")
        counter[asset] += 1
    if counter.keys() != allowed:
        raise ValueError("SOURCE_MEDIA_REPLAY_ASSET_DRIFT")
    return counter


def _block_inventory(document, body_media):
    """Compare protected text and structure independently of image/page order."""
    def without_media(value):
        if isinstance(value, list):
            return [
                without_media(child) for child in value
                if not isinstance(child, dict) or child.get("type") != "image"
            ]
        if not isinstance(value, dict):
            return value
        cleaned = {}
        for key, child in value.items():
            if key in ("images", "block_id", "source_order"):
                continue
            protected = without_media(child)
            if (
                key == "blocks" and isinstance(child, list) and child and not protected
                and "type" not in value and isinstance(value.get("text"), str)
            ):
                # An item may wrap text solely to position a child figure.
                continue
            cleaned[key] = protected
        # List items and table cells with only text use the scalar shape.
        if cleaned.keys() == {"text"}:
            return cleaned["text"]
        return cleaned

    if (
        not isinstance(document, dict)
        or not isinstance(document.get("blocks"), list)
        or any(not isinstance(block, dict) for block in document["blocks"])
    ):
        raise ValueError("SOURCE_MEDIA_REPLAY_DOCUMENT_INVALID")
    blocks = without_media(document["blocks"])
    if body_media == "application/pdf":
        # Ordered capture previously placed OCR pages after native pages.
        return tuple(sorted(digest_json(block) for block in blocks))
    return tuple(digest_json(block) for block in blocks)


def _source_replay_row(cur, source_revision_id):
    return cur.execute("""
        SELECT s.source_revision_id, s.canonical_article_id, s.source_fingerprint,
               s.body_source_snapshot_id, s.resource_manifest, s.evidence_manifest,
               s.source_document, s.source_images, s.source_body, s.source_steps, s.captured_at, s.projection_status,
               s.projection_version, a.provider_slug, a.vehicle_id, a.vehicle_configuration_id,
               a.source_vehicle_ref, a.source_article_ref, a.membership_status, a.takedown_status,
               a.current_canonical_revision_id,
               o.source_observation_id, o.source_fetch_job_id, o.request_generation,
               o.body_provider_revision, o.resource_provenance,
               o.captured_context, o.descriptor_source_snapshot_id, o.resolution_source_snapshot_id
        FROM canonical_article_source_revisions s
        JOIN canonical_articles a USING (canonical_article_id)
        JOIN LATERAL (
            SELECT * FROM canonical_article_source_observations o
            WHERE o.source_revision_id = s.source_revision_id
              AND o.canonical_article_id = s.canonical_article_id
            ORDER BY o.captured_at, o.source_observation_id
            LIMIT 1
        ) o ON true
        WHERE s.source_revision_id = %s
        """, (source_revision_id,)).fetchone()


def load_media_replay_binding(cur, source_revision_id, *, lock=False, ordinals=False,
                              positioned_labels=False, banktwo_list_starts=False) -> MediaReplayBinding:
    """Select one immutable source observation and all its current snapshot rights."""
    row = _source_replay_row(cur, source_revision_id)
    if row is None:
        raise ValueError("SOURCE_MEDIA_REPLAY_SOURCE_NOT_FOUND")
    versions = MEDIA_REPLAY_SOURCE_VERSIONS
    if ordinals:
        versions = versions | {MEDIA_REPLAY_PROJECTION_VERSION}
    if positioned_labels or banktwo_list_starts:
        versions = versions | {"source-projection-v5"}
    if row["projection_version"] not in versions:
        raise ValueError("SOURCE_MEDIA_REPLAY_UNSUPPORTED")
    if row["membership_status"] != "active" or row["takedown_status"] != "active":
        raise ValueError("SOURCE_MEDIA_REPLAY_WITHDRAWN")

    context = _context(row)
    manifest = _rows(row["resource_manifest"])
    provenance = _rows(row["resource_provenance"])
    evidence = _rows(row["evidence_manifest"])
    snapshot_ids = _resource_binding(
        row, context, manifest, provenance, ordinals=ordinals, positioned_labels=positioned_labels,
        banktwo_list_starts=banktwo_list_starts,
    )
    if ordinals and manifest[0]["media_type"] == "application/pdf":
        raise ValueError("SOURCE_MEDIA_REPLAY_UNSUPPORTED")
    expected_evidence = context.evidence_ids or ("source:" + str(snapshot_id(manifest[0]["sha256"])),)
    if evidence != tuple(
        {"evidence_id": item, "body_source_snapshot_id": str(row["body_source_snapshot_id"])}
        for item in expected_evidence
    ):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    snapshots = _load_snapshots(
        cur, snapshot_ids | {context.descriptor_snapshot_id, context.resolution_snapshot_id},
        resource_ids=snapshot_ids, lock=lock,
    )
    snapshots_by_id = {snapshot.id: snapshot for snapshot in snapshots}
    for resource in provenance:
        snapshot = snapshots_by_id[_uuid(resource["source_snapshot_id"])]
        if (snapshot.digest != resource["sha256"] or snapshot.object_key != resource["object_key"]
                or snapshot.artifact_digest != resource["sha256"]
                or snapshot.artifact_key != resource["object_key"]
                or snapshot.media_type != resource["media_type"]):
            raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    _check_review_quarantine(cur, snapshot_ids | {context.descriptor_snapshot_id}, lock=lock)
    return MediaReplayBinding(
        canonical_article_id=row["canonical_article_id"],
        source_revision_id=row["source_revision_id"],
        source_observation_id=row["source_observation_id"],
        projection_version=row["projection_version"],
        source_fingerprint=row["source_fingerprint"],
        body_sha256=manifest[0]["sha256"],
        body_source_snapshot_id=row["body_source_snapshot_id"],
        context=context,
        resource_manifest=manifest,
        resource_provenance=provenance,
        evidence_manifest=evidence,
        source_document_hash=digest_json(row["source_document"]),
        source_document=row["source_document"],
        _source_assets=_asset_inventory(row["source_images"], provenance),
        captured_at=row["captured_at"],
        snapshots=snapshots,
    )


def validate_media_replay_result(binding: MediaReplayBinding, captured: CapturedSource, *, ordinals=False) -> None:
    """Revalidate an offline replay against the exact retained observation."""
    target = ORDINAL_REPLAY_PROJECTION_VERSION if ordinals else MEDIA_REPLAY_PROJECTION_VERSION
    if (
        captured.projection_version != target
        or captured.context != binding.context
        or captured.body_source_snapshot_id != binding.body_source_snapshot_id
        or captured.captured_at != binding.captured_at
        or captured.source_fingerprint != binding.source_fingerprint
        or tuple(captured.resource_manifest) != binding.resource_manifest
        or tuple(captured.resource_provenance) != binding.resource_provenance
        or tuple(captured.evidence_manifest) != binding.evidence_manifest
        or captured.resources != binding.resource_provenance
        or captured.projection_status != "readable"
    ):
        raise ValueError("SOURCE_MEDIA_REPLAY_BINDING_MISMATCH")
    if validate_ordered_document(captured.source_document, strict=True):
        raise ValueError("SOURCE_MEDIA_REPLAY_DOCUMENT_INVALID")
    if ordinals:
        if not has_only_list_ordinal_additions(binding.source_document, captured.source_document):
            raise ValueError("SOURCE_MEDIA_REPLAY_ORDINAL_DRIFT")
    else:
        media = binding.resource_manifest[0]["media_type"]
        if _block_inventory(captured.source_document, media) != _block_inventory(binding.source_document, media):
            raise ValueError("SOURCE_MEDIA_REPLAY_TEXT_DRIFT")
    if _asset_inventory(captured.source_images, binding.resource_provenance) != binding._source_assets:
        raise ValueError("SOURCE_MEDIA_REPLAY_ASSET_DRIFT")
    if project_document(captured.source_document) != (
        captured.source_body, captured.source_steps, captured.source_images,
    ):
        raise ValueError("SOURCE_MEDIA_REPLAY_PROJECTION_DRIFT")
    if media_replay_document_hash(captured) == binding.source_document_hash:
        raise ValueError("SOURCE_MEDIA_REPLAY_UNCHANGED")


def _raster_matches(mime: str, payload: bytes) -> bool:
    # Match the public image reader's raster signatures before replaying bytes.
    if mime == "image/png":
        return payload.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return payload.startswith(b"\xff\xd8\xff")
    if mime == "image/gif":
        return payload.startswith((b"GIF87a", b"GIF89a"))
    return payload.startswith(b"RIFF") and payload[8:15] == b"WEBPVP8"


def _read_objects(binding, object_store, remaining):
    verified = {}
    total = 0
    read_asset = getattr(object_store, "get_replay_asset", None)
    for resource in binding.resource_provenance:
        remaining()
        key, mime = resource["object_key"], resource["media_type"]
        if key in verified:
            if verified[key][1] != mime:
                raise ValueError("SOURCE_MEDIA_REPLAY_OBJECT_MISMATCH")
            continue
        asset_reader = read_asset if resource["role"] in {"asset", "asset_original", "embedded_asset"} else None
        limit = min(_MAX_TOTAL_BYTES if asset_reader else _MAX_OBJECT_BYTES, _MAX_TOTAL_BYTES - total)
        if limit <= 0:
            raise ValueError("SOURCE_MEDIA_REPLAY_OBJECT_LIMIT")
        try:
            data = (asset_reader or object_store.get_object)(key, max_bytes=limit)
        except Exception:
            raise ValueError("SOURCE_MEDIA_REPLAY_OBJECT_UNAVAILABLE") from None
        remaining()
        if (not isinstance(data, bytes) or not 0 < len(data) <= limit
                or sha256(data).hexdigest() != resource["sha256"]
                or (mime in DISPLAYABLE_RASTER_MEDIA and not _raster_matches(mime, data))):
            raise ValueError("SOURCE_MEDIA_REPLAY_OBJECT_MISMATCH")
        total += len(data)
        verified[key] = (data, mime)
    return verified


class _OfflineConnector:
    def __init__(self, provider, resources, verified):
        self.provider = provider
        self._envelopes = {}
        direct_refs = [row["opaque_ref"] for row in resources if row["role"] == "asset"]
        for resource in resources:
            role = resource["role"]
            # Capture must render the retained SVG; the PNG is the exact sink expectation.
            if role == "embedded_asset" or "derived_from_sha256" in resource:
                continue
            body = {"kind": "article" if role == "body" else "asset",
                    "media_type": resource["media_type"], "sha256": resource["sha256"]}
            if role == "body":
                body["asset_resource_refs"] = direct_refs
                if "asset_bindings" in resource:
                    body["asset_bindings"] = resource["asset_bindings"]
                if "article_link_bindings" in resource:
                    body["article_link_bindings"] = resource["article_link_bindings"]
            self._envelopes[resource["opaque_ref"]] = SourceEnvelopeV1(
                resource["request_id"], self.provider, resource["source_revision"],
                resource["fetched_at"], resource["locator"], body,
                raw_resource=verified[resource["object_key"]][0],
            )

    def read_resource(self, ref, *, timeout):
        if timeout <= 0 or ref not in self._envelopes:
            raise SourceConnectorError("SOURCE_MEDIA_REPLAY_UNBOUND_RESOURCE")
        return self._envelopes[ref]


class _VerifyOnlySink:
    def __init__(self, verified):
        self._verified = verified

    def put_object(self, key, payload, media_type):
        if self._verified.get(key) != (payload, media_type):
            raise ValueError("SOURCE_MEDIA_REPLAY_OBJECT_MISMATCH")


def _validate_retained_layout_binding(binding, captured, layout):
    manifest = ({**binding.resource_manifest[0], **layout}, *binding.resource_manifest[1:])
    provenance = ({**binding.resource_provenance[0], **layout}, *binding.resource_provenance[1:])
    if (captured.context != binding.context or captured.captured_at != binding.captured_at
            or captured.projection_version != "source-projection-v5" or captured.projection_status != "readable"
            or captured.body_source_snapshot_id != binding.body_source_snapshot_id
            or tuple(captured.resource_manifest) != manifest or tuple(captured.resource_provenance) != provenance
            or captured.resources != provenance or tuple(captured.evidence_manifest) != binding.evidence_manifest
            or captured.source_fingerprint != _replay_fingerprint(binding.context, manifest, provenance[0].get("asset_bindings"))
            or captured.source_fingerprint == binding.source_fingerprint):
        raise ValueError("SOURCE_LAYOUT_REPLAY_BINDING_MISMATCH")

def _capture_retained_layout(binding, objects, remaining, **options):
    """Project the archived bytes with the chosen layout and reuse verified object receipts."""
    provider = binding.context.key.provider
    connector = _OfflineConnector(provider, binding.resource_provenance, objects)
    parsed = capture_source_article(
        binding.context, registry={provider: connector}, object_store=_VerifyOnlySink(objects),
        deadline_seconds=remaining(), **options,
    )
    snapshots = {str(snapshot_id(row["sha256"])): row["source_snapshot_id"] for row in binding.resource_provenance}
    manifest = [dict(row) for row in parsed.resource_manifest]
    provenance = _remap_snapshot_references(parsed.resource_provenance, snapshots)
    resources = [_remap_snapshot_references(row, snapshots) for row in parsed.resources]
    for index, (saved, refreshed) in enumerate(zip(binding.resource_manifest, manifest, strict=True)):
        if (saved.get("derivation_version") in SUPPORTED_RASTERIZER_VERSIONS
                and refreshed.get("derivation_version") == RASTERIZER_VERSION and refreshed["sha256"] == saved["sha256"]):
            # The original converter label remains accurate for these identical bytes.
            for row in (manifest[index], provenance[index], resources[index]):
                row["derivation_version"] = saved["derivation_version"]
    document = _remap_snapshot_references(parsed.source_document, snapshots)
    body, steps, images = project_document(document)
    if parsed.image_only:
        body = parsed.source_body
    return replace(
        parsed, captured_at=binding.captured_at, body_source_snapshot_id=binding.body_source_snapshot_id,
        source_fingerprint=_replay_fingerprint(binding.context, manifest, provenance[0].get("asset_bindings")),
        resources=tuple(resources), resource_manifest=manifest, resource_provenance=provenance,
        evidence_manifest=_remap_snapshot_references(parsed.evidence_manifest, snapshots),
        source_document=document, source_body=body, source_steps=steps, source_images=images,
    )


def _replay(repo, source_revision_id, object_store, deadline, *, ordinals):
    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise ValueError("SOURCE_MEDIA_REPLAY_DEADLINE")
        return seconds

    with repo.connect() as conn, conn.cursor(row_factory=dict_row) as cur:
        binding = load_media_replay_binding(cur, source_revision_id, ordinals=ordinals)
    verified = _read_objects(binding, object_store, remaining)
    if ordinals:
        raw, mime = verified[binding.resource_provenance[0]["object_key"]]
        markup = raw.decode("utf-8-sig") if mime == "text/html" else json.dumps(json.loads(raw))
        if _REVERSED_HTML_LIST.search(markup):
            raise ValueError("SOURCE_MEDIA_REPLAY_UNSUPPORTED")
    client = _OfflineConnector(binding.context.key.provider, binding.resource_provenance, verified)
    try:
        replayed = capture_source_article(
            binding.context, registry={client.provider: client},
            object_store=_VerifyOnlySink(verified), deadline_seconds=remaining(),
            keep_inline_article_links=(
                binding.resource_manifest[0].get("html_inline_article_link_layout") == HTML_INLINE_ARTICLE_LINK_LAYOUT
            ),
        )
    except SourceConnectorError as error:
        code = "DEADLINE" if error.code in ("CAPTURE_DEADLINE", "UPSTREAM_UNAVAILABLE") else "CAPTURE_MISMATCH"
        raise ValueError("SOURCE_MEDIA_REPLAY_" + code) from None
    remaining()
    snapshot_ids = {
        str(snapshot_id(resource["sha256"])): resource["source_snapshot_id"]
        for resource in binding.resource_provenance
    }
    manifest = [dict(resource) for resource in replayed.resource_manifest]
    provenance = [dict(resource) for resource in replayed.resource_provenance]
    resources = [dict(resource) for resource in replayed.resources]
    # A retained v1 SVG can rasterize to the same verified PNG under v2. Keep
    # its original derivation label so replay remains bound to the observation.
    for index, (retained, current) in enumerate(zip(binding.resource_manifest, manifest, strict=True)):
        if (retained.get("derivation_version") in SUPPORTED_RASTERIZER_VERSIONS
                and retained.get("derivation_version") != RASTERIZER_VERSION
                and current.get("derivation_version") == RASTERIZER_VERSION):
            manifest[index]["derivation_version"] = retained["derivation_version"]
            provenance[index]["derivation_version"] = retained["derivation_version"]
            for resource in resources:
                if (resource.get("sha256") == current["sha256"]
                        and resource.get("derived_from_sha256") == current["derived_from_sha256"]):
                    resource["derivation_version"] = retained["derivation_version"]
    captured = replace(
        replayed, projection_version=ORDINAL_REPLAY_PROJECTION_VERSION if ordinals else MEDIA_REPLAY_PROJECTION_VERSION,
        captured_at=binding.captured_at, body_source_snapshot_id=binding.body_source_snapshot_id,
        resources=tuple(_remap_snapshot_references(resource, snapshot_ids) for resource in resources),
        resource_manifest=manifest,
        resource_provenance=_remap_snapshot_references(provenance, snapshot_ids),
        source_fingerprint=_replay_fingerprint(binding.context, manifest, provenance[0].get("asset_bindings")),
        evidence_manifest=_remap_snapshot_references(replayed.evidence_manifest, snapshot_ids),
    )
    validate_media_replay_result(binding, captured, ordinals=ordinals)
    remaining()
    return binding, captured


def preview_media_replay(repo, source_revision_id, *, object_store, deadline_seconds=30, ordinals=False):
    """Reparse retained source bytes for a media or authored-ordinal correction."""
    if (isinstance(deadline_seconds, bool) or not isinstance(deadline_seconds, (int, float))
            or not math.isfinite(deadline_seconds) or not 0 < deadline_seconds <= 30):
        raise ValueError("SOURCE_MEDIA_REPLAY_DEADLINE_INVALID")
    deadline = monotonic() + deadline_seconds
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(_replay, repo, source_revision_id, object_store, deadline, ordinals=ordinals).result(
            timeout=deadline_seconds,
        )
    except TimeoutError:
        raise ValueError("SOURCE_MEDIA_REPLAY_DEADLINE") from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def reproject_media_source(repo, source_revision_id, *, object_store, deadline_seconds=30) -> CapturedSource:
    """Return only the new projection for callers that do not apply it."""
    return preview_media_replay(
        repo, source_revision_id, object_store=object_store, deadline_seconds=deadline_seconds,
    )[1]
