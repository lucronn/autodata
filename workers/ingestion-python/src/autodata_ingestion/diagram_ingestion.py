"""Attach verified, optional vector renderings to committed Workshop source images."""

from hashlib import sha256
import logging
import re
import zlib
from time import monotonic

from psycopg.types.json import Jsonb

from . import diagram_queue
from .article_lifecycle_types import RETAINED_MEDIA_REPLAY_MAX_BYTES
from .diagram_render import MAX_VECTOR_BYTES, render_diagram
from .source_media_replay import _key
from .svg_rasterization import MAX_INPUT_BYTES

_log = logging.getLogger(__name__)
_CAPTURE_BUDGET_SECONDS = 12.0
_GEOMETRY_INK_CHECK = 4
_RASTER_TYPES = {"image/png", "image/gif", "image/webp", "image/jpeg"}


def _eligible(conn, digests, *, lock=False):
    query = """
        SELECT a.content_sha256 AS digest, a.object_key, a.media_type,
               a.metadata->'diagram_vector' AS vector
        FROM source_artifacts a
        JOIN source_snapshots s USING (source_snapshot_id, content_sha256, object_key)
        WHERE a.content_sha256 = ANY(%s::bpchar[]) AND a.extraction_status <> 'quarantined'
          AND s.takedown_status='active' AND jsonb_typeof(a.metadata)='object'
          AND NOT EXISTS (
              SELECT 1 FROM source_review_items q
              WHERE q.item_kind='quarantine' AND q.status<>'approved'
                AND q.source_snapshot_ids ? s.source_snapshot_id::text
          )
        ORDER BY a.content_sha256
    """
    if lock:
        query += " FOR UPDATE OF a FOR SHARE OF s"
    rows = conn.execute(query, (list(digests),)).fetchall()
    return {row["digest"]: row for row in rows if row["object_key"] == _key(row["digest"])}


def _read(objects, digest, limit):
    data = objects.get_replay_asset(_key(digest), max_bytes=limit)
    if sha256(data).hexdigest() != digest:
        raise ValueError("DIAGRAM_DIGEST_MISMATCH")
    return data


def _publish(repo, objects, inputs, digest, diagram, *, pending=None):
    # Object keys are immutable. A retry can safely reuse bytes uploaded before
    # an interrupted transaction. Only expose the pointer after read-back.
    vector = sha256(diagram.svg).hexdigest()
    objects.put_object(_key(vector), diagram.svg, "image/svg+xml")
    _read(objects, vector, MAX_VECTOR_BYTES)
    metadata = {"version": 1, "sha256": vector, "kind": diagram.kind,
                "width": diagram.width, "height": diagram.height}
    if diagram.kind == "geometry":
        metadata["ink_check"] = _GEOMETRY_INK_CHECK
    previous = inputs[digest]["vector"]
    with repo.connect() as conn:
        if pending is not None and not diagram_queue.allowed(conn, pending):
            return False
        if _eligible(conn, inputs, lock=True) != inputs:
            return False
        result = conn.execute("""
            UPDATE source_artifacts
            SET metadata=jsonb_set(metadata, '{diagram_vector}', %s)
            WHERE content_sha256=%s AND object_key=%s
              AND metadata->'diagram_vector' IS NOT DISTINCT FROM %s::jsonb
              AND (NOT metadata ? 'raster_dimensions' OR metadata->'raster_dimensions'=%s)
        """, (Jsonb(metadata), digest, _key(digest), Jsonb(previous) if previous is not None else None,
              Jsonb({"width": diagram.width, "height": diagram.height})))
        return result.rowcount == 1


def _smaller_trace(objects, previous, diagram):
    """Only replace a verified trace if both its raw and compressed forms shrink."""
    if (diagram.kind != "trace" or diagram.width != previous.get("width")
            or diagram.height != previous.get("height")):
        return False
    digest = previous.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        return False
    if sha256(diagram.svg).hexdigest() == digest:
        return False
    old = _read(objects, digest, MAX_VECTOR_BYTES)
    return len(diagram.svg) < len(old) and len(zlib.compress(diagram.svg)) < len(zlib.compress(old))


def _derivative(objects, approved, resource, deadline, *, compact_traces=False):
    digest = resource["sha256"]
    parent = resource.get("derived_from_sha256")
    if digest not in approved or approved[digest]["media_type"] != resource["media_type"]:
        return None
    previous = approved[digest]["vector"]
    # Recheck older geometry against its original SVG. The first proof had
    # no ink_check field. Exact traces only need the opt-in compaction pass.
    compact = False
    if previous is not None:
        if not isinstance(previous, dict) or previous.get("version") != 1:
            return None
        compact = compact_traces and previous.get("kind") == "trace"
        ink_check = previous.get("ink_check", 1)
        recheck = (parent and previous.get("kind") == "geometry"
                   and type(ink_check) is int and 1 <= ink_check < _GEOMETRY_INK_CHECK)
        if not compact and not recheck:
            return None
    inputs = {digest: approved[digest]}
    svg = b""
    if parent:
        if parent not in approved or approved[parent]["media_type"] != "image/svg+xml":
            return None
        inputs[parent] = approved[parent]
        svg = _read(objects, parent, MAX_INPUT_BYTES)
    raster = _read(objects, digest, RETAINED_MEDIA_REPLAY_MAX_BYTES)
    # Shaded traces require the embedded PNG to prove the captured pixels
    # even when revisiting an older trace. Compaction only accepts a smaller trace.
    diagram = render_diagram(raster, svg, timeout=deadline - monotonic())
    if not diagram or compact and not _smaller_trace(objects, previous, diagram):
        return None
    return inputs, diagram


def _ordered_assets(images, provenance):
    visible = {item["content_sha256"] for item in images if item.get("status") == "available"
               and item.get("content_sha256") and item.get("storage_key") == _key(item["content_sha256"])}
    assets = {
        r["sha256"]: r for r in provenance
        if r.get("role") in {"asset", "embedded_asset"} and r.get("media_type") in _RASTER_TYPES
        and r.get("sha256") in visible and r.get("object_key") == _key(r["sha256"])
    }
    originals = {r["sha256"] for r in provenance if r.get("role") == "asset_original"
                 and r.get("media_type") == "image/svg+xml" and r.get("object_key") == _key(r["sha256"])}
    # Prefer genuine geometry and lossless diagrams over photographs.
    bound = [asset for asset in assets.values()
             if not asset.get("derived_from_sha256") or asset["derived_from_sha256"] in originals]
    return sorted(bound, key=lambda asset: asset["media_type"] == "image/jpeg")


def _digests(assets):
    return {digest for asset in assets for digest in (asset["sha256"], asset.get("derived_from_sha256")) if digest}


def enrich_diagrams(repo, objects, images, provenance, *, stopped, budget=_CAPTURE_BUDGET_SECONDS,
                    compact_traces=False, source_revision_id=None):
    """Run after committing the readable source. A missing vector never blocks publication."""
    if not images or not callable(getattr(objects, "get_replay_asset", None)):
        return 0
    deadline = monotonic() + budget
    assets = _ordered_assets(images, provenance)
    if not assets:
        return 0
    with repo.connect() as conn:
        approved = _eligible(conn, _digests(assets))
    count = 0
    for asset in assets:
        if stopped():
            return count
        if monotonic() >= deadline:
            break
        try:
            result = _derivative(objects, approved, asset, deadline, compact_traces=compact_traces)
            if stopped():
                return count
            if monotonic() >= deadline:
                break
            if result:
                inputs, diagram = result
                count += _publish(repo, objects, inputs, asset["sha256"], diagram)
        except Exception as error:
            _log.warning("Workshop diagram skipped (%s)", type(error).__name__)
    else:
        return count
    # A renderer can hit the remainder of the budget and return None.
    # Resume at this image with a fresh render timeout.
    if source_revision_id is not None:
        with repo.connect() as conn:
            diagram_queue.advance(conn, source_revision_id, None, {"version": 1, "digest": asset["sha256"]})
    return count


def _resume_diagram(repo, objects, providers, stopped):
    with repo.connect() as conn:
        row = diagram_queue.next_pending(conn, providers)
        if row is None or stopped():
            return False
        revision, cursor = row["source_revision_id"], row["cursor"]
        manifest, provenance = row["resource_manifest"], row["resource_provenance"]
        if (not diagram_queue.allowed(conn, row) or not provenance or len(manifest) != len(provenance)
                or any(not isinstance(entry, dict) or not isinstance(resource, dict)
                       or not entry.items() <= resource.items() for entry, resource in zip(manifest, provenance))):
            return diagram_queue.advance(conn, revision, cursor, None)
        assets = _ordered_assets(row["source_images"], provenance)
        index = next((i for i, asset in enumerate(assets) if asset["sha256"] == cursor.get("digest")), None)
        if index is None:
            return diagram_queue.advance(conn, revision, cursor, None)
        asset = assets[index]
        approved = _eligible(conn, _digests([asset]))
    following = None
    if index + 1 < len(assets):
        following = {"version": 1, "digest": assets[index + 1]["sha256"]}
    try:
        result = _derivative(objects, approved, asset, monotonic() + _CAPTURE_BUDGET_SECONDS)
        if result and not stopped():
            inputs, diagram = result
            _publish(repo, objects, inputs, asset["sha256"], diagram, pending=row)
    except Exception as error:
        _log.warning("Deferred Workshop diagram skipped (%s)", type(error).__name__)
        if not cursor.get("retried"):
            following = {**cursor, "retried": True}
    if stopped():
        return False
    with repo.connect() as conn:
        return diagram_queue.advance(conn, revision, cursor, following)


def resume_diagram(repo, objects, providers, *, stopped):
    """Run at most one retained image per idle turn, without holding locks during IO."""
    if stopped():
        return False
    try:
        return _resume_diagram(repo, objects, providers, stopped)
    except Exception as error:
        _log.warning("Workshop diagram continuation paused (%s)", type(error).__name__)
        return False
