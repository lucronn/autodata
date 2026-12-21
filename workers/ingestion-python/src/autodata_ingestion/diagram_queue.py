"""Per-revision continuation markers for optional, retained diagram work."""

from psycopg.types.json import Jsonb

from .source_job_persistence import source_bound_rewrite_source_allowed


def advance(conn, source_revision_id, previous, cursor):
    # The same body may occur in several vehicles. Change only our revision's
    # entry, and never rewind a cursor if a capture or another worker won.
    result = conn.execute("""
        UPDATE source_artifacts b SET metadata = CASE
          WHEN %(cursor)s::jsonb IS NULL AND
               (b.metadata->'workshop_diagram_queue') - s.source_revision_id::text = '{}'::jsonb
            THEN b.metadata - 'workshop_diagram_queue'
          WHEN %(cursor)s::jsonb IS NULL THEN
            b.metadata #- ARRAY['workshop_diagram_queue', s.source_revision_id::text]
          ELSE jsonb_set(b.metadata, '{workshop_diagram_queue}',
            COALESCE(b.metadata->'workshop_diagram_queue', '{}'::jsonb)
            || jsonb_build_object(s.source_revision_id::text, %(cursor)s::jsonb))
          END
        FROM canonical_article_source_revisions s
        JOIN canonical_articles a USING (canonical_article_id)
        WHERE s.source_revision_id=%(revision)s AND b.source_snapshot_id=s.body_source_snapshot_id
          AND (b.metadata->'workshop_diagram_queue'->(s.source_revision_id::text))
                IS NOT DISTINCT FROM %(previous)s::jsonb
          AND jsonb_typeof(b.metadata)='object'
          AND COALESCE(jsonb_typeof(b.metadata->'workshop_diagram_queue'), 'object')='object'
          AND (%(cursor)s::jsonb IS NULL OR (a.current_source_revision_id=s.source_revision_id
               AND b.extraction_status<>'quarantined'))
        """, {"revision": source_revision_id, "previous": Jsonb(previous) if previous is not None else None,
              "cursor": Jsonb(cursor) if cursor is not None else None})
    return result.rowcount == 1


def next_pending(conn, providers):
    # Expand only marked bodies. An observation and its image list are
    # immutable, so a restart can reconstruct the original capture order.
    return conn.execute("""
        WITH pending AS MATERIALIZED (
            SELECT b.source_snapshot_id, entry.key, entry.value
            FROM source_artifacts b
            CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(b.metadata->'workshop_diagram_queue')='object'
                THEN b.metadata->'workshop_diagram_queue' ELSE '{}'::jsonb END) entry
            WHERE b.metadata ? 'workshop_diagram_queue' AND entry.value->'version'='1'::jsonb
        )
        SELECT s.source_revision_id, p.value AS cursor, s.source_images, s.resource_manifest,
               (SELECT o.resource_provenance FROM canonical_article_source_observations o
                WHERE o.source_revision_id=s.source_revision_id AND o.canonical_article_id=s.canonical_article_id
                ORDER BY o.captured_at, o.source_observation_id LIMIT 1) AS resource_provenance
        FROM pending p
        JOIN canonical_article_source_revisions s
          ON s.source_revision_id=CASE WHEN p.key ~ '^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$'
                                       THEN p.key::uuid END
         AND s.body_source_snapshot_id=p.source_snapshot_id
        JOIN canonical_articles a USING (canonical_article_id)
        WHERE a.provider_slug=ANY(%s)
        ORDER BY s.captured_at, s.source_revision_id LIMIT 1
        """, (providers,)).fetchone()


def allowed(conn, pending):
    """Recheck both the exact cursor and current rights under short locks."""
    revision = pending["source_revision_id"]
    article = conn.execute("""
        SELECT a.* FROM canonical_articles a
        JOIN canonical_article_source_revisions s USING (canonical_article_id)
        JOIN source_artifacts b ON b.source_snapshot_id=s.body_source_snapshot_id
        WHERE s.source_revision_id=%s AND a.current_source_revision_id=s.source_revision_id
          AND b.metadata->'workshop_diagram_queue'->(s.source_revision_id::text)=%s
        FOR SHARE OF a, b
        """, (revision, Jsonb(pending["cursor"]))).fetchone()
    return article is not None and source_bound_rewrite_source_allowed(conn, article, revision)
