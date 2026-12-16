BEGIN;

-- Only the current, eligible source revisions for the selected vehicle can
-- contribute a size. Retain contradictory values so they prevent a match.
CREATE TABLE workshop_tool_evidence (
    source_revision_id uuid NOT NULL,
    canonical_article_id uuid NOT NULL,
    component text NOT NULL CHECK (component <> ''),
    socket_sizes text[] NOT NULL,
    edit_slots jsonb NOT NULL CHECK (jsonb_typeof(edit_slots) = 'array'),
    reviewed_sources text[] NOT NULL,
    PRIMARY KEY (source_revision_id, component),
    FOREIGN KEY (source_revision_id, canonical_article_id)
        REFERENCES canonical_article_source_revisions (source_revision_id, canonical_article_id)
        ON DELETE CASCADE,
    CHECK (cardinality(socket_sizes) > 0 OR jsonb_array_length(edit_slots) > 0)
);

CREATE INDEX workshop_tool_evidence_component ON workshop_tool_evidence(component);

INSERT INTO schema_migrations(version) VALUES ('057_workshop_tool_evidence')
ON CONFLICT DO NOTHING;

COMMIT;
