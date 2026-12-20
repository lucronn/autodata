"""Stage a higher-originality draft against an exact, still-served publication."""

import json
from uuid import UUID

from .article_lifecycle_types import (
    NORMALIZATION_VERSION, PUBLISHED_REWRITE_PROFILE, digest_json, transformation_key,
)
from .retained_inline_article_links import INLINE_LINKS_FIELD, inline_article_link_labels
from .source_job_persistence import (
    ACTIVE, _cursor, _insert_source_bound_job, _result, source_bound_rewrite_source_allowed,
    transform_owner_matches,
)
from .workshop_quality import assess_workshop_revision, fixed_wording_below_minimum


def _publication(cur, article):
    """Bind to the same immutable observation used by load_source_revision."""
    row = cur.execute("""
        SELECT r.canonical_article_revision_id, r.canonical_article_id, r.source_revision_id,
               s.source_fingerprint, s.projection_version, body.content_sha256 AS body_sha256,
               r.normalized_source_document, r.canonical_document,
               r.normalized_source_hash, r.rewrite_result_hash, r.transformation_key,
               v.review_status, o.source_observation_id, o.source_fetch_job_id, o.request_generation
        FROM catalog_article_current v
        JOIN canonical_article_revisions r ON r.canonical_article_revision_id=v.canonical_revision_id
        JOIN canonical_article_source_revisions s ON s.source_revision_id=v.source_revision_id
        JOIN source_snapshots body ON body.source_snapshot_id=s.body_source_snapshot_id
        JOIN source_fetch_jobs prior ON prior.source_fetch_job_id=v.job_id
        JOIN canonical_article_source_observations o ON o.source_revision_id=s.source_revision_id
            AND o.canonical_article_id=v.canonical_article_id
        WHERE v.canonical_article_id=%s AND v.canonical_revision_id=%s AND v.source_revision_id=%s
          AND v.content_origin='canonical' AND prior.source_fetch_job_id=%s
          AND prior.status='completed' AND prior.job_kind='article' AND NOT prior.retryable
          AND prior.transformation_key=r.transformation_key AND prior.source_revision_id=s.source_revision_id
          AND prior.canonical_article_id=v.canonical_article_id AND prior.provider_slug=v.provider_slug
          AND prior.canonical_vehicle_id=v.vehicle_id AND prior.source_vehicle_ref=v.source_vehicle_ref
          AND prior.source_article_ref=v.source_article_ref AND prior.request_generation<=%s
        ORDER BY o.captured_at, o.source_observation_id LIMIT 1
    """, (article["canonical_article_id"], article["current_canonical_revision_id"],
          article["current_source_revision_id"], article["current_job_id"], article["request_generation"])).fetchone()
    if (row is None or article["target_normalization_version"] != NORMALIZATION_VERSION
            or row["transformation_key"] != _key(article, row, article["target_rewrite_profile_version"])
            or row["normalized_source_hash"] != digest_json(row["normalized_source_document"])
            or row["rewrite_result_hash"] != digest_json(row["canonical_document"])):
        raise ValueError("PUBLISHED_REWRITE_STALE")
    observation = (row["source_observation_id"], row["source_fetch_job_id"], row["request_generation"])
    if not source_bound_rewrite_source_allowed(
        cur, article, article["current_source_revision_id"], predecessor_observation=observation,
        require_current_observation_scope=True,
    ):
        raise ValueError("PUBLISHED_REWRITE_SOURCE_UNAVAILABLE")
    _bind_links(cur, row)
    return row


def _check_links(row, document):
    """An unchanged source gives each retained reference the same block and label."""
    from .retained_banktwo_notice_publication import _link_successors

    links = row["links"]
    if links:
        try:
            successors = _link_successors(links, row["canonical_document"], document, body_sha256=row["body_sha256"])
        except ValueError:
            raise ValueError("PUBLISHED_REWRITE_LINK_INVALID") from None
        if successors != links:
            raise ValueError("PUBLISHED_REWRITE_LINK_INVALID")
    if not row["inline"]:
        return {}
    return inline_article_link_labels({**document, INLINE_LINKS_FIELD: row["inline"]})


def _bind_links(cur, row):
    from .retained_banktwo_notice_publication import _retained_link_rows

    row["links"] = _retained_link_rows(cur, row)
    inline = cur.execute("""
        SELECT block_id, item_index, label, label_sha256, authored_id_sha256, target_ref_sha256, body_sha256
        FROM canonical_article_inline_link_bindings
        WHERE canonical_article_revision_id=%s AND canonical_article_id=%s AND source_revision_id=%s
        ORDER BY block_id COLLATE "C", item_index, label_sha256 COLLATE "C" LIMIT 129
    """, (row["canonical_article_revision_id"], row["canonical_article_id"], row["source_revision_id"])).fetchall()
    if len(row["links"]) + len(inline) > 128:
        raise ValueError("PUBLISHED_REWRITE_LINK_INVALID")
    for link in inline:
        if link.pop("body_sha256") != row["body_sha256"]:
            raise ValueError("PUBLISHED_REWRITE_LINK_INVALID")
    row["inline"] = inline
    _check_links(row, row["canonical_document"])
    row["link_labels"] = _check_links(row, row["normalized_source_document"])


def transfer_published_links(cur, prior, revision):
    """Carry only checked bindings to the new revision, in its publication transaction."""
    _check_links(prior, revision["canonical_document"])
    target = {
        "article": revision["canonical_article_id"], "source": revision["source_revision_id"],
        "revision": revision["canonical_article_revision_id"], "body": prior["body_sha256"],
    }
    for link in prior["links"]:
        cur.execute("""
            INSERT INTO canonical_article_link_bindings(canonical_article_id, source_revision_id,
                canonical_article_revision_id, body_sha256, block_id, label_sha256, authored_id_sha256, target_ref_sha256)
            VALUES (%(article)s, %(source)s, %(revision)s, %(body)s, %(block_id)s, %(label_sha256)s,
                    %(authored_id_sha256)s, %(target_ref_sha256)s)
        """, {**target, **link})
    for link in prior["inline"]:
        cur.execute("""
            INSERT INTO canonical_article_inline_link_bindings(canonical_article_id, source_revision_id,
                canonical_article_revision_id, body_sha256, block_id, item_index, label, label_sha256,
                authored_id_sha256, target_ref_sha256)
            VALUES (%(article)s, %(source)s, %(revision)s, %(body)s, %(block_id)s, %(item_index)s, %(label)s,
                    %(label_sha256)s, %(authored_id_sha256)s, %(target_ref_sha256)s)
        """, {**target, **link})


def _key(article, row, profile):
    return transformation_key(
        article["canonical_article_id"], row["source_fingerprint"], NORMALIZATION_VERSION, profile,
        projection_version=row["projection_version"],
    )


def _binding(article, row, generation, *, use_passages):
    marker = {
        "version": 1,
        "source_revision_id": str(article["current_source_revision_id"]),
        "source_observation_id": str(row["source_observation_id"]),
        "source_hash": row["normalized_source_hash"],
        "prior_generation": generation,
        "prior_job_id": str(article["current_job_id"]),
        "prior_canonical_revision_id": str(article["current_canonical_revision_id"]),
        "prior_rewrite_profile": article["target_rewrite_profile_version"],
        "prior_review": row["review_status"],
        "prior_document_hash": row["rewrite_result_hash"],
        "prior_links_hash": digest_json([row["links"], row["inline"]]),
        "link_labels": row["link_labels"],
    }
    if use_passages:
        from .held_draft import publication_patch_plan

        patch = publication_patch_plan(
            row["normalized_source_document"], row["canonical_document"], row["link_labels"],
        )
        if patch is not None:
            marker["draft_format"] = "published-passages-v1"
            marker["publication_patch"] = patch
    return marker


def _matches_binding(article, row, job):
    # Older reservations use the full article format for their entire lifetime.
    marker = job["checkpoint"].get("source_bound_rewrite")
    return isinstance(marker, dict) and marker == _binding(
        article, row, job["request_generation"] - 1, use_passages="draft_format" in marker,
    )


def require_published_rewrite_rights(cur, job, article):
    """Recheck the original, its review and access before dispatch and publication."""
    row = _publication(cur, article)
    if (not transform_owner_matches(article, job)
            or not _matches_binding(article, row, job)
            or job["checkpoint"].get("normalized_hash") != row["normalized_source_hash"]
            or job["transformation_key"] != _key(article, row, PUBLISHED_REWRITE_PROFILE)):
        raise ValueError("PUBLISHED_REWRITE_STALE")
    return row


def _check_replacement_input(cur, article, row):
    """Check the current worker input before reserving the only replacement job."""
    from .procedure_normalize import normalize_captured_document
    from .procedure_rewrite import build_rewrite_prompt, rewrite_prompt_context
    from .procedure_rewrite_auto import _base_auto_prompt
    from .source_media_replay import _source_replay_row

    captured = _source_replay_row(cur, row["source_revision_id"])
    if (captured is None or captured["canonical_article_id"] != row["canonical_article_id"]
            or captured["source_observation_id"] != row["source_observation_id"]
            or normalize_captured_document(captured) != row["normalized_source_document"]):
        raise ValueError("PUBLISHED_REWRITE_SOURCE_CHANGED")
    source = row["normalized_source_document"]
    plan = _base_auto_prompt(
        source, context={"link_labels": row["link_labels"]}, profile_version=PUBLISHED_REWRITE_PROFILE,
        include_unique_tokens=True,
    )
    if fixed_wording_below_minimum(source, json.loads(plan)["slots"], row["link_labels"]):
        raise ValueError("PUBLISHED_REWRITE_FIXED_WORDING")
    marker = _binding(article, row, article["request_generation"], use_passages=True)
    context = rewrite_prompt_context(PUBLISHED_REWRITE_PROFILE, {"source_bound_rewrite": marker}, None)
    prompt = build_rewrite_prompt(source, context=context, profile_version=PUBLISHED_REWRITE_PROFILE)
    if len(prompt.encode()) > 200 * 1024:
        raise ValueError("REWRITE_INPUT_LIMIT")
    return marker


def schedule_published_rewrite(
    repo, canonical_article_id, *, expected_job_id, expected_source_revision_id,
    expected_published_revision_id, actor, reason, apply=False,
):
    """Preview or reserve one operator-selected draft, keeping the reading view intact."""
    article_id, prior_id, source_id, revision_id = (
        UUID(str(value)) for value in (
            canonical_article_id, expected_job_id, expected_source_revision_id, expected_published_revision_id,
        )
    )
    if not all(isinstance(value, str) and value.strip() and len(value) <= limit and value.isprintable()
               for value, limit in ((actor, 256), (reason, 2048))):
        raise ValueError("PUBLISHED_REWRITE_AUDIT_INVALID")
    with repo.connect() as conn, _cursor(conn) as cur:
        if not apply:
            cur.execute("SET TRANSACTION READ ONLY")
        article = cur.execute(
            "SELECT * FROM canonical_articles WHERE canonical_article_id=%s" + (" FOR UPDATE" if apply else ""),
            (article_id,),
        ).fetchone()
        if article is None or source_id != article["current_source_revision_id"]:
            raise ValueError("PUBLISHED_REWRITE_STALE")
        row = _publication(cur, article)
        key = _key(article, row, PUBLISHED_REWRITE_PROFILE)
        # The article lock serializes admissions. Never lock a job while holding it.
        existing = cur.execute("SELECT * FROM source_fetch_jobs WHERE transformation_key=%s", (key,)).fetchone()
        if existing:
            marker = existing["checkpoint"].get("source_bound_rewrite", {})
            if (not isinstance(marker, dict) or marker.get("prior_job_id") != str(prior_id)
                    or marker.get("prior_canonical_revision_id") != str(revision_id)
                    or existing["source_revision_id"] != source_id
                    or existing["canonical_article_id"] != article_id
                    or existing["rewrite_profile_version"] != PUBLISHED_REWRITE_PROFILE
                    or existing["request_generation"] != article["request_generation"]):
                raise ValueError("PUBLISHED_REWRITE_STALE")
            if existing["status"] == "completed":
                if article["current_job_id"] != existing["source_fetch_job_id"] or row["transformation_key"] != key:
                    raise ValueError("PUBLISHED_REWRITE_STALE")
            elif (not transform_owner_matches(article, existing)
                  or not _matches_binding(article, row, existing)):
                raise ValueError("PUBLISHED_REWRITE_STALE")
            return _result(cur, article, existing)
        if prior_id != article["current_job_id"] or revision_id != article["current_canonical_revision_id"]:
            raise ValueError("PUBLISHED_REWRITE_STALE")
        report = assess_workshop_revision(
            row["normalized_source_document"], row["canonical_document"], revision_id, retained_labels=row["link_labels"],
        )
        if 100 * report["new_phrases"] >= report["minimum"] * report["phrases"]:
            raise ValueError("PUBLISHED_REWRITE_NOT_REQUIRED")
        if cur.execute("""SELECT 1 FROM source_fetch_jobs WHERE canonical_article_id=%s
                AND job_kind='article' AND status=ANY(%s)""", (article_id, list(ACTIVE))).fetchone():
            raise ValueError("PUBLISHED_REWRITE_BUSY")
        marker = _check_replacement_input(cur, article, row)
        if not apply:
            return None
        generation = article["request_generation"]
        checkpoint = {
            "source_bound_rewrite": marker,
            "refresh_actor": actor, "refresh_reason": reason,
        }
        job = _insert_source_bound_job(
            cur, article, source_id, key, generation + 1, PUBLISHED_REWRITE_PROFILE, checkpoint,
        )
        # Reserve the unique generation even on failure. Only the final publication
        # transaction may change the reader's current job, profile and revision.
        cur.execute("UPDATE canonical_articles SET request_generation=%s WHERE canonical_article_id=%s",
                    (generation + 1, article_id))
        return _result(cur, article, job, True)
