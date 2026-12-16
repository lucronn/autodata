"""Index socket evidence at capture without changing the source or model input."""

from collections import defaultdict

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .workshop_tool_references import socket_edit_slots, socket_references


# Reviewed fitments apply only to standard factory hardware. Record the
# references privately so a reviewer can check the part and the tool choice.
_FACTORY_WHEEL_NUTS = {
    ("US", "2015", "gmc", "terrain"): (
        "22 mm",
        (
            "https://www.1aauto.com/how-to-replace-front-hub-assembly-2010-17-gmc-terrain/video/45805",
            "https://www.1aauto.com/how-to-replace-front-brakes-2010-17-gmc-terrain/video/52113",
            "https://www.dormanproducts.com/gsearch.aspx?year=2015&make=GMC&model=Terrain&parttype=Wheel%2520Lug%2520Nut",
        ),
    ),
}


def _needs_position(component):
    # A title such as "Front brakes" cannot safely qualify every fastener
    # in its instructions. Require the location on the part itself.
    return component.startswith(("brake caliper ", "brake bleeder ", "axle nut", "wheel hub nut", "oxygen sensor"))


def tool_evidence(document, title, vehicle):
    sizes = socket_references(document, title)
    edits = defaultdict(list)
    for block_id, index, component, phrase in socket_edit_slots(document, title):
        edits[component].append({"block_id": block_id, "item_index": index, "phrase": phrase})

    for component in sorted(sizes.keys() | edits.keys()):
        values = set() if _needs_position(component) else sizes.get(component, set())
        if not values and component not in edits:
            continue
        sources = ()
        if component == "wheel nut" and component in edits:
            fitment = (
                str(vehicle.get("region")).upper(), str(vehicle.get("model_year") or vehicle.get("year")),
                str(vehicle.get("make")).casefold(), str(vehicle.get("model")).casefold(),
            )
            if fitment in _FACTORY_WHEEL_NUTS:
                size, sources = _FACTORY_WHEEL_NUTS[fitment]
                values.add(size)
        yield component, sorted(values), edits[component], list(sources)


def index_tool_evidence(cur, revision, article, document, title, vehicle):
    count = 0
    for component, sizes, slots, sources in tool_evidence(document, title, vehicle):
        cur.execute("""
            INSERT INTO workshop_tool_evidence
                (source_revision_id, canonical_article_id, component, socket_sizes, edit_slots, reviewed_sources)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_revision_id, component) DO UPDATE SET
                socket_sizes=EXCLUDED.socket_sizes, edit_slots=EXCLUDED.edit_slots,
                reviewed_sources=EXCLUDED.reviewed_sources
        """, (revision, article, component, sizes, Jsonb(slots), sources))
        count += 1
    return count


def backfill_tool_evidence(repo):
    """Use the original capture context for existing current source revisions."""
    count = 0
    with repo.connect() as conn, conn.cursor(row_factory=dict_row) as cur:
        with conn.cursor(name="tool_captures", row_factory=dict_row) as captures:
            captures.execute("""
                SELECT s.source_revision_id, s.canonical_article_id, s.source_document, o.captured_context
                FROM canonical_article_source_revisions s
                JOIN canonical_articles a ON a.current_source_revision_id=s.source_revision_id
                JOIN LATERAL (
                    SELECT captured_context FROM canonical_article_source_observations
                    WHERE source_revision_id=s.source_revision_id
                    ORDER BY captured_at, source_observation_id LIMIT 1
                ) o ON true
                WHERE a.vehicle_configuration_id IS NOT NULL AND a.membership_status='active'
                    AND s.source_document::text ILIKE '%socket%'
            """)
            for row in captures:
                context = row["captured_context"]
                count += index_tool_evidence(
                    cur, row["source_revision_id"], row["canonical_article_id"], row["source_document"],
                    context["descriptor"].get("title") or "", context["vehicle"],
                )
    return count
