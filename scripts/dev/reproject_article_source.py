#!/usr/bin/env python3
"""Preview or apply one verified projection from a retained article source."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "workers/ingestion-python/src"))
from autodata_ingestion.source_revision_reprojection import reproject_stored_source, apply_source_reprojection
from autodata_ingestion.article_lifecycle_types import article_id, digest_json


def article_archive(repo=None, object_store=None):
    if repo is None or object_store is None:
        from autodata_ingestion.worker import ArticleRepository, ArticleObjectStore
        if repo is None: repo = ArticleRepository()
        if object_store is None:
            endpoint = os.environ["AUTODATA_S3_ENDPOINT"]
            parsed = urlsplit(endpoint if "://" in endpoint else "http://" + endpoint)
            object_store = ArticleObjectStore(endpoint=parsed.netloc, secure=parsed.scheme == "https",
                access_key=os.environ["AUTODATA_S3_ACCESS_KEY"], secret_key=os.environ["AUTODATA_S3_SECRET_KEY"],
                bucket=os.environ["AUTODATA_SOURCE_BUCKET"])
    return repo, object_store


def main(argv=None, *, repo=None, object_store=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--article-id", type=UUID, required=True)
    parser.add_argument("--source-revision-id", type=UUID, required=True)
    replays = parser.add_mutually_exclusive_group()
    replays.add_argument("--retained-media", action="store_true", help="Replay retained article figures")
    replays.add_argument("--retained-bulletin-pages", action="store_true",
                         help="Restore a scanned bulletin without its hidden duplicate search text")
    replays.add_argument("--retained-table-spans", action="store_true", help="Restore authored spans in retained HTML tables")
    replays.add_argument("--retained-table-geometry", action="store_true",
                         help="Restore authored headers and spans in retained HTML tables")
    replays.add_argument("--svg-archive", type=Path, help="Restore figures from a private archive created by stage-svg")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--apply", action="store_true")
    parser.add_argument("--actor")
    parser.add_argument("--reason")
    parser.add_argument("--expected-fingerprint")
    parser.add_argument("--expected-body-sha256")
    parser.add_argument("--expected-observation-id", type=UUID)
    parser.add_argument("--expected-document-sha256")
    parser.add_argument("--expected-corrected-fingerprint")
    parser.add_argument("--expected-provenance-sha256")
    args = parser.parse_args(argv)
    if args.apply and not all((args.actor, args.reason, args.expected_fingerprint, args.expected_body_sha256)):
        parser.error("--apply requires --actor, --reason, --expected-fingerprint and --expected-body-sha256")
    if (args.apply and (args.retained_media or args.retained_bulletin_pages or args.retained_table_spans
                        or args.retained_table_geometry or args.svg_archive is not None)
            and not (args.expected_observation_id and args.expected_document_sha256)):
        parser.error("retained repair requires --expected-observation-id and --expected-document-sha256 on apply")
    if (args.apply and args.svg_archive is not None
            and not (args.expected_corrected_fingerprint and args.expected_provenance_sha256)):
        parser.error("SVG recovery requires --expected-corrected-fingerprint and --expected-provenance-sha256 on apply")
    repo, object_store = article_archive(repo, object_store)
    if args.svg_archive is not None:
        print(json.dumps(replay_svg(args, repo, object_store), sort_keys=True))
        return 0
    if args.retained_table_spans or args.retained_table_geometry:
        print(json.dumps(replay_retained_table(args, repo, object_store), sort_keys=True))
        return 0
    if args.retained_media or args.retained_bulletin_pages:
        result = replay_media(args, repo, object_store)
        print(json.dumps(result, sort_keys=True))
        return 0

    captured = reproject_stored_source(repo, args.source_revision_id, object_store=object_store)
    if article_id(captured.context.key) != args.article_id:
        raise ValueError("SOURCE_REPLAY_ARTICLE_MISMATCH")
    body_sha = captured.resource_manifest[0]["sha256"]
    result = {"status": "preview", "article_id": str(args.article_id), "source_revision_id": str(args.source_revision_id),
        "projection_version": captured.projection_version, "source_fingerprint": captured.source_fingerprint,
        "body_sha256": body_sha, "body_snapshot_id": str(captured.body_source_snapshot_id),
        "resource_count": len(captured.resource_manifest), "block_count": len(captured.source_document["blocks"]),
        "image_count": len(captured.source_images), "text_length": len(captured.source_body)}
    if args.apply:
        if (args.expected_fingerprint != captured.source_fingerprint or args.expected_body_sha256 != body_sha):
            raise ValueError("SOURCE_REPLAY_PREVIEW_BINDING_MISMATCH")
        result.update(apply_source_reprojection(repo, args.article_id, args.source_revision_id, captured,
                                               actor=args.actor, reason=args.reason))
    print(json.dumps(result, sort_keys=True))
    return 0


def replay_media(args, repo, object_store):
    from autodata_ingestion.source_media_replay import media_replay_document_hash, preview_media_replay
    from autodata_ingestion.source_revision_reprojection import apply_media_reprojection

    result = {"article_id": str(args.article_id), "original_source_revision_id": str(args.source_revision_id)}
    preview = preview_media_replay
    if args.retained_bulletin_pages:
        from autodata_ingestion.bulletin_page_replay import preview_bulletin_page_replay
        preview = preview_bulletin_page_replay
    if args.apply:
        result.update(apply_media_reprojection(
            repo, args.article_id, args.source_revision_id, object_store=object_store,
            expected_observation_id=args.expected_observation_id,
            expected_fingerprint=args.expected_fingerprint,
            expected_body_sha256=args.expected_body_sha256,
            expected_document_sha256=args.expected_document_sha256,
            actor=args.actor, reason=args.reason, bulletin_pages=args.retained_bulletin_pages,
        ))
        return result

    binding, captured = preview(repo, args.source_revision_id, object_store=object_store)
    if binding.canonical_article_id != args.article_id:
        raise ValueError("SOURCE_REPLAY_ARTICLE_MISMATCH")
    return {
        **result,
        "status": "preview",
        "source_observation_id": str(binding.source_observation_id),
        "source_fingerprint": binding.source_fingerprint,
        "body_sha256": binding.body_sha256,
        "document_sha256": media_replay_document_hash(captured),
        "projection_version": captured.projection_version,
        "resource_count": len(captured.resource_manifest),
        "block_count": len(captured.source_document["blocks"]),
        "image_count": len(captured.source_images),
    }


def replay_retained_table(args, repo, object_store):
    from autodata_ingestion.source_revision_reprojection import apply_table_reprojection
    from autodata_ingestion.source_table_replay import preview_table_replay

    if args.apply:
        return apply_table_reprojection(
            repo, args.article_id, args.source_revision_id, object_store=object_store,
            expected_observation_id=args.expected_observation_id,
            expected_fingerprint=args.expected_fingerprint,
            expected_body_sha256=args.expected_body_sha256,
            expected_document_sha256=args.expected_document_sha256,
            actor=args.actor, reason=args.reason, geometry=args.retained_table_geometry,
        )
    preview = preview_table_replay
    if args.retained_table_geometry:
        from autodata_ingestion.source_table_geometry import preview_table_geometry

        preview = preview_table_geometry
    binding, captured = preview(repo, args.source_revision_id, object_store=object_store)
    row = binding.row
    if row["canonical_article_id"] != args.article_id:
        raise ValueError("SOURCE_TABLE_REPLAY_ARTICLE_MISMATCH")
    canonical = row["current_canonical_revision_id"]
    return {
        "status": "preview",
        "article_id": str(args.article_id),
        "original_source_revision_id": str(args.source_revision_id),
        "source_observation_id": str(row["source_observation_id"]),
        "current_canonical_revision_id": str(canonical) if canonical else None,
        "requires_canonical_repair": canonical is not None,
        "source_fingerprint": row["source_fingerprint"],
        "corrected_source_fingerprint": captured.source_fingerprint,
        "body_sha256": row["resource_manifest"][0]["sha256"],
        "document_sha256": digest_json(captured.source_document),
        "projection_version": captured.projection_version,
    }


def replay_svg(args, repo, object_store):
    from autodata_ingestion.source_revision_reprojection import (
        apply_svg_reprojection, preview_svg_reprojection, svg_reprojection_digests,
    )

    if args.apply:
        return apply_svg_reprojection(
            repo, args.article_id, args.source_revision_id, object_store=object_store, svg_archive=args.svg_archive,
            expected_observation_id=args.expected_observation_id,
            expected_fingerprint=args.expected_fingerprint,
            expected_body_sha256=args.expected_body_sha256,
            expected_document_sha256=args.expected_document_sha256,
            expected_corrected_fingerprint=args.expected_corrected_fingerprint,
            expected_provenance_sha256=args.expected_provenance_sha256,
            actor=args.actor, reason=args.reason,
        )
    binding, captured, _ = preview_svg_reprojection(
        repo, args.source_revision_id, object_store=object_store, svg_archive=args.svg_archive,
    )
    if binding.canonical_article_id != args.article_id:
        raise ValueError("SOURCE_SVG_REPLAY_ARTICLE_MISMATCH")
    canonical = binding.row["current_canonical_revision_id"]
    return {
        "status": "preview",
        "article_id": str(args.article_id),
        "original_source_revision_id": str(binding.source_revision_id),
        "source_observation_id": str(binding.source_observation_id),
        "current_canonical_revision_id": str(canonical) if canonical else None,
        "requires_canonical_repair": canonical is not None,
        "source_fingerprint": binding.source_fingerprint,
        "body_sha256": binding.body_sha256,
        "restored_figure_count": sum("derived_from_sha256" in resource for resource in captured.resource_manifest),
        "projection_version": captured.projection_version,
        **svg_reprojection_digests(captured),
    }


if __name__ == "__main__":
    try: sys.exit(main())
    except Exception as error:
        # Never print provider refs, raw body, environment values or SDK exceptions.
        code = str(error) if isinstance(error, ValueError) else ""
        if not re.fullmatch(r"SOURCE_(?:TABLE_REPLAY|SVG_(?:REPLAY|RECOVERY|ARCHIVE))_[A-Z_]+", code):
            code = "SOURCE_REPLAY_FAILED"
        print(json.dumps({"status": "error", "code": code}), file=sys.stderr)
        sys.exit(1)
