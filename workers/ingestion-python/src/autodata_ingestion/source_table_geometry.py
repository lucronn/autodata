"""Recover authored table layout from archived supplier HTML."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import re
from time import monotonic

from psycopg.rows import dict_row

from .article_document import _number_blocks, build_ordered_document, validate_ordered_document
from .article_lifecycle_types import (
    CapturedSource, HTML_TABLE_CELL_HEADER_LAYOUT, HTML_TABLE_LIST_LAYOUT, HTML_TABLE_SPAN_LAYOUT,
    SOURCE_PROJECTION_VERSIONS,
)
from .banktwo_connector import ArticleParser
from .source_adapters import SourceResource, adapt_bound_article
from .source_article_capture import project_document
from .source_media_replay import (
    _MAX_OBJECT_BYTES, _check_review_quarantine, _context, _key, _load_snapshots, _replay_fingerprint,
    _rows, _source_replay_row, _uuid,
)
from .source_table_replay import TableReplayBinding


_SPANS = {"rowspan": 65_534, "colspan": 1_000}
_SCOPES = {"row", "col", "rowgroup", "colgroup"}
_GEOMETRY = {"table_header", "header_scope", *_SPANS}
_LISTS = {"ordered_list", "unordered_list"}
_BLOCK_META = {"type", "source_order", "block_id", "evidence_ids"}
_OPTIONS = {
    "keep_html_table_cell_headers": True, "keep_html_table_spans": True, "keep_html_nested_tables": True,
    "keep_html_table_captions": True, "keep_html_media_table_headers": True,
}
TABLE_GEOMETRY_PROJECTION_VERSION = "source-projection-v5"


def _cells(row):
    return row if isinstance(row, list) else row["cells"]


@dataclass(frozen=True)
class _TableRow:
    table: dict
    cells: list
    headers: bool
    number: int


def _tables(blocks):
    for block in blocks:
        if block["type"] == "table":
            columns = block.get("columns") or []
            rows = [_TableRow(block, columns, True, 0)] if columns else []
            rows.extend(_TableRow(block, _cells(row), False, number) for number, row in enumerate(block["rows"], 1))
            yield rows
            for row in rows:
                for cell in row.cells:
                    if isinstance(cell, dict):
                        yield from _tables(cell.get("blocks") or [])
        elif block["type"] in {"ordered_list", "unordered_list"}:
            for item in block["items"]:
                if isinstance(item, dict):
                    yield from _tables(item.get("blocks") or [])


def _cell_text(value):
    if isinstance(value, str):
        return value
    if value.get("type") in {"image", "table"}:
        return ""
    parts = [value.get(field) for field in ("label", "text", "action", "caption")]
    parts.extend(value.get("instructions") or [])
    parts.extend(_cell_text(child) for field in ("blocks", "items") for child in value.get(field) or [])
    return " ".join(part for part in parts if isinstance(part, str) and part)


def _normalized_text(cell):
    return re.sub(r"\s+", " ", _cell_text(cell)).strip()


def _as_cell(value):
    return {"text": value} if isinstance(value, str) else value


def _geometry(cell):
    return {key: cell[key] for key in _GEOMETRY if key in cell}


def _valid_geometry(fields, *, existing):
    if any(type(fields[name]) is not int or not 1 < fields[name] <= maximum
           for name, maximum in _SPANS.items() if name in fields):
        return False
    if "table_header" in fields and fields["table_header"] is not True:
        return False
    if "header_scope" in fields:
        return fields["header_scope"] in _SCOPES and (fields.get("table_header") or existing.get("table_header")) is True
    return True


def _aligned_cells(before, after):
    previous = list(_tables(before["blocks"]))
    current = list(_tables(after["blocks"]))
    if len(previous) != len(current):
        raise ValueError("SOURCE_TABLE_GEOMETRY_TABLE_DRIFT")
    for old_rows, new_rows in zip(previous, current, strict=True):
        if [len(row.cells) for row in old_rows] != [len(row.cells) for row in new_rows]:
            raise ValueError("SOURCE_TABLE_GEOMETRY_ROW_DRIFT")
        yield from zip(old_rows, new_rows, strict=True)


def _portable_list_blocks(blocks):
    """Only move literal paths that have no separate artifact or link bindings."""
    for block in blocks:
        if block["type"] == "paragraph":
            if set(block) - _BLOCK_META - {"text"}:
                return False
        elif block["type"] in _LISTS:
            if set(block) - _BLOCK_META - {"items", "start"}:
                return False
            for item in block["items"]:
                if isinstance(item, dict) and (
                    set(item) - {"text", "number", "blocks"}
                    or not _portable_list_blocks(item.get("blocks", []))
                ):
                    return False
        else:
            return False
    return True


def _has_cell_list(cell):
    return cell.get("protected_text") is True and any(block["type"] in _LISTS for block in cell.get("blocks", []))


def _can_restore_cell_list(before, after):
    return (
        not (set(before) - _GEOMETRY - {"text"})
        and after.get("text") == "" and _has_cell_list(after) and _portable_list_blocks(after["blocks"])
        and _normalized_text(before) == _normalized_text(after)
    )


def _list_layout(cell, row, index):
    blocks = deepcopy(cell["blocks"])
    evidence = row.table["evidence_ids"]

    def bind(children):
        for block in children:
            block["evidence_ids"] = evidence
            if block["type"] in _LISTS:
                for item in block["items"]:
                    if isinstance(item, dict):
                        bind(item.get("blocks", []))

    bind(blocks)
    parent = row.table["block_id"]
    position = f"column:{index + 1:04d}" if row.headers else f"row:{row.number:04d}:cell:{index + 1:04d}"
    _number_blocks(blocks, f"{parent}:{position}")
    return {"text": "", "blocks": blocks, "protected_text": True}


def restore_table_geometry(document, markup):
    """Join every source cell to its stored position before adding typed fields."""
    parser = ArticleParser(**_OPTIONS)
    parser.feed(markup)
    parser.close()
    return _restore_from_blocks(document, parser.blocks)


def _restore_from_blocks(document, blocks, *, table_lists=False):
    projected = build_ordered_document({}, blocks, preserve_marked_cells=True, preserve_structured_columns=True)
    restored = deepcopy(document)
    lists_restored = False
    for before, after in _aligned_cells(restored, projected):
        previous_text = tuple(map(_normalized_text, before.cells))
        if previous_text != tuple(map(_normalized_text, after.cells)):
            raise ValueError("SOURCE_TABLE_GEOMETRY_CELL_DRIFT")
        for index, (stored, candidate) in enumerate(zip(before.cells, after.cells, strict=True)):
            original = _as_cell(stored)
            candidate = _as_cell(candidate)
            upcoming = _geometry(candidate)
            retained = _geometry(original)
            if any(upcoming.get(key) != value for key, value in retained.items()):
                raise ValueError("SOURCE_TABLE_GEOMETRY_EXISTING_ROLE_DRIFT")
            if before.headers:
                upcoming = {key: value for key, value in upcoming.items() if key not in {"table_header", "header_scope"}}
            elif after.headers and "table_header" not in upcoming:
                raise ValueError("SOURCE_TABLE_GEOMETRY_UNPROVED_HEADER")
            extra = {key: value for key, value in upcoming.items() if key not in retained}
            if not _valid_geometry(extra, existing=retained):
                raise ValueError("SOURCE_TABLE_GEOMETRY_INVALID_ROLE")
            if table_lists and _has_cell_list(candidate):
                if not _can_restore_cell_list(original, candidate):
                    raise ValueError("SOURCE_TABLE_LIST_CELL_DRIFT")
                extra.update(_list_layout(candidate, before, index))
                lists_restored = True
            if extra:
                before.cells[index] = {**original, **extra}
    if table_lists and not lists_restored:
        raise ValueError("SOURCE_TABLE_LIST_UNCHANGED")
    if restored == document:
        raise ValueError("SOURCE_TABLE_GEOMETRY_UNCHANGED")
    if not _only_table_additions(document, restored, table_lists=table_lists) or validate_ordered_document(restored, strict=True):
        raise ValueError("SOURCE_TABLE_GEOMETRY_DOCUMENT_INVALID")
    return restored


def has_only_table_geometry_additions(before, after):
    """Check that removing valid cell geometry additions yields the same document."""
    return _only_table_additions(before, after, table_lists=False)


def _only_table_additions(before, after, *, table_lists):
    original = deepcopy(after)
    changed = False
    try:
        # Restore nested cells first so the enclosing cell can match exactly.
        for previous, current in reversed(list(_aligned_cells(before, original))):
            for index, (old_cell, new_cell) in enumerate(zip(previous.cells, current.cells, strict=True)):
                if old_cell == new_cell or not isinstance(new_cell, dict):
                    continue
                old = _as_cell(old_cell)
                fields = {key: new_cell[key] for key in _GEOMETRY if key in new_cell and key not in old}
                if not _valid_geometry(fields, existing=old):
                    return False
                if table_lists and _can_restore_cell_list(old, new_cell):
                    fields.update(_list_layout(new_cell, current, index))
                if fields and new_cell == {**old, **fields}:
                    changed = True
                    current.cells[index] = old_cell
    except (TypeError, KeyError, ValueError):
        return False
    return changed and original == before


def transfer_table_geometry(original, restored, target, *, table_lists=False):
    """Apply proven layout to the same cells in a normalized or published document."""
    if not _only_table_additions(original, restored, table_lists=table_lists):
        raise ValueError("SOURCE_TABLE_GEOMETRY_DOCUMENT_INVALID")
    result = deepcopy(target)
    for (before, after), (_, destination) in zip(
        _aligned_cells(original, restored), _aligned_cells(original, result), strict=True,
    ):
        if before.headers != destination.headers or tuple(map(_normalized_text, before.cells)) != tuple(map(_normalized_text, destination.cells)):
            raise ValueError("SOURCE_TABLE_GEOMETRY_CELL_DRIFT")
        for index, (old, new, target_cell) in enumerate(zip(before.cells, after.cells, destination.cells, strict=True)):
            if old == new:
                continue
            target_cell = _as_cell(target_cell)
            old_fields, target_fields = _geometry(_as_cell(old)), _geometry(target_cell)
            if old_fields != target_fields:
                raise ValueError("SOURCE_TABLE_GEOMETRY_EXISTING_ROLE_DRIFT")
            additions = {key: value for key, value in _geometry(_as_cell(new)).items() if key not in old_fields}
            if table_lists and _can_restore_cell_list(_as_cell(old), _as_cell(new)):
                if not _can_restore_cell_list(target_cell, new):
                    raise ValueError("SOURCE_TABLE_LIST_CELL_DRIFT")
                additions.update(_list_layout(new, destination, index))
            destination.cells[index] = {**target_cell, **additions}
    if not _only_table_additions(target, result, table_lists=table_lists) or validate_ordered_document(result, strict=True):
        raise ValueError("SOURCE_TABLE_GEOMETRY_DOCUMENT_INVALID")
    return result


def load_table_geometry_binding(cur, source_revision_id, *, lock=False):
    """Validate the retained document, resource receipts, and current source rights."""
    row = _source_replay_row(cur, source_revision_id)
    if (
        row is None or row["provider_slug"] not in {"bankone", "banktwo"}
        or row["projection_version"] not in SOURCE_PROJECTION_VERSIONS
        or row["vehicle_configuration_id"] is None or row["projection_status"] != "readable"
        or row["membership_status"] != "active" or row["takedown_status"] != "active"
        or validate_ordered_document(row["source_document"], strict=True)
    ):
        raise ValueError("SOURCE_TABLE_GEOMETRY_UNSUPPORTED")
    context = _context(row)
    manifest, provenance = _rows(row["resource_manifest"]), _rows(row["resource_provenance"])
    if not manifest or len(manifest) != len(provenance):
        raise ValueError("SOURCE_TABLE_GEOMETRY_BINDING_MISMATCH")
    body = manifest[0]
    if (body.get("role") != "body" or body.get("media_type") not in {"text/html", "application/hal+json"}
            or body.get("html_table_cell_header_layout") is not None
            or body.get("opaque_ref") != (context.descriptor.get("resource_ref") or context.descriptor.get("body_resource_ref"))
            or _uuid(provenance[0].get("source_snapshot_id")) != row["body_source_snapshot_id"]
            or _replay_fingerprint(context, manifest, provenance[0].get("asset_bindings")) != row["source_fingerprint"]):
        raise ValueError("SOURCE_TABLE_GEOMETRY_BINDING_MISMATCH")
    resources = {}
    for entry, owner in zip(manifest, provenance, strict=True):
        if (owner.get("provider") != row["provider_slug"]
                or any(owner.get(key) != value for key, value in entry.items())):
            raise ValueError("SOURCE_TABLE_GEOMETRY_BINDING_MISMATCH")
        if entry.get("failure_code"):
            if (entry.get("role") != "asset" or set(owner) != {*entry, "provider"}
                    or set(entry) != {"role", "opaque_ref", "failure_code"}):
                raise ValueError("SOURCE_TABLE_GEOMETRY_BINDING_MISMATCH")
            continue
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or owner.get("object_key") != _key(digest):
            raise ValueError("SOURCE_TABLE_GEOMETRY_BINDING_MISMATCH")
        item = (digest, owner["object_key"], entry.get("media_type"))
        source_id = _uuid(owner.get("source_snapshot_id"))
        if resources.setdefault(source_id, item) != item:
            raise ValueError("SOURCE_TABLE_GEOMETRY_BINDING_MISMATCH")
    ids = set(resources) | {context.descriptor_snapshot_id, context.resolution_snapshot_id}
    snapshots = _load_snapshots(cur, ids, resource_ids=set(resources), lock=lock)
    for snapshot in snapshots:
        if snapshot.id in resources and (
            resources[snapshot.id] != (snapshot.digest, snapshot.object_key, snapshot.media_type)
            or snapshot.digest != snapshot.artifact_digest or snapshot.object_key != snapshot.artifact_key
        ):
            raise ValueError("SOURCE_TABLE_GEOMETRY_BINDING_MISMATCH")
    _check_review_quarantine(cur, ids, lock=lock)
    return TableReplayBinding(row, snapshots, context)


def _replay(captured_binding, object_store, *, table_lists):
    row, context = captured_binding.row, captured_binding.context
    manifest, provenance = deepcopy(row["resource_manifest"]), deepcopy(row["resource_provenance"])
    owner = provenance[0]
    raw = object_store.get_object(owner["object_key"], max_bytes=_MAX_OBJECT_BYTES)
    if not isinstance(raw, bytes) or len(raw) > _MAX_OBJECT_BYTES or sha256(raw).hexdigest() != owner["sha256"]:
        raise ValueError("SOURCE_TABLE_GEOMETRY_BODY_MISMATCH")
    body = SourceResource.from_bytes(owner["locator"], owner["source_revision"], raw, owner["media_type"], owner["locator"])
    parsed = adapt_bound_article(body, context, keep_html_table_lists=table_lists, **_OPTIONS)
    document = _restore_from_blocks(row["source_document"], parsed["blocks"], table_lists=table_lists)
    body_before, steps_before, images_before = project_document(row["source_document"])
    body_after, steps_after, images_after = project_document(document, preserve_table_list_scope=table_lists)
    bodies_match = body_before.split() == body_after.split() if table_lists else body_before == body_after
    if not bodies_match or steps_before != steps_after or images_before != images_after:
        raise ValueError("SOURCE_TABLE_GEOMETRY_PROJECTION_DRIFT")
    markers = {"html_table_cell_header_layout": HTML_TABLE_CELL_HEADER_LAYOUT}
    if parsed.get("html_table_spans"):
        markers["html_table_span_layout"] = HTML_TABLE_SPAN_LAYOUT
    if table_lists:
        markers["html_table_list_layout"] = HTML_TABLE_LIST_LAYOUT
    manifest[0].update(markers)
    owner.update(markers)
    version = max(row["projection_version"], TABLE_GEOMETRY_PROJECTION_VERSION, key=SOURCE_PROJECTION_VERSIONS.index)
    return CapturedSource(
        context, _replay_fingerprint(context, manifest, owner.get("asset_bindings")), row["body_source_snapshot_id"],
        tuple(item for item in provenance if not item.get("failure_code")), manifest, provenance, document,
        row["source_images"], row["source_body"], row["source_steps"], row["evidence_manifest"],
        row["projection_status"], row["captured_at"], projection_version=version,
    )


def preview_table_geometry(repo, source_revision_id, *, object_store, deadline_seconds=30, table_lists=False):
    if not 0 < deadline_seconds <= 30:
        raise ValueError("SOURCE_TABLE_GEOMETRY_DEADLINE_INVALID")
    deadline = monotonic() + deadline_seconds
    with repo.connect() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SET LOCAL statement_timeout='5s'")
        binding = load_table_geometry_binding(cur, source_revision_id)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        captured = pool.submit(_replay, binding, object_store, table_lists=table_lists).result(
            timeout=max(0, deadline - monotonic()),
        )
    except TimeoutError:
        raise ValueError("SOURCE_TABLE_GEOMETRY_DEADLINE") from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return binding, captured
