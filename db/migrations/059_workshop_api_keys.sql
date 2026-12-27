BEGIN;

-- Adopt the bank services' existing verifier table in place. The original
-- VPS bootstrap stored digests and usage timestamps without display metadata.
CREATE TABLE IF NOT EXISTS managed_api_keys (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    service text NOT NULL CHECK (service IN ('bankone', 'banktwo')),
    key_digest bytea NOT NULL UNIQUE CHECK (octet_length(key_digest) = 32),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz,
    revoked_at timestamptz,
    last_used_at timestamptz
);

ALTER TABLE managed_api_keys
    ADD COLUMN IF NOT EXISTS label text,
    ADD COLUMN IF NOT EXISTS key_prefix text,
    ADD COLUMN workshop_managed boolean NOT NULL DEFAULT false;

UPDATE managed_api_keys
SET label = 'Workshop ingestion', key_prefix = 'adk_' || service || '_', workshop_managed = true
WHERE label IS NULL AND key_prefix IS NULL;

ALTER TABLE managed_api_keys
    ALTER COLUMN label SET NOT NULL,
    ALTER COLUMN key_prefix SET NOT NULL,
    ADD CHECK (length(label) BETWEEN 1 AND 100),
    ADD CHECK (length(key_prefix) BETWEEN 8 AND 32),
    ADD UNIQUE (id, service);

CREATE TABLE managed_api_key_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key_id uuid NOT NULL,
    service text NOT NULL,
    action text NOT NULL CHECK (action IN ('created', 'revoked')),
    actor text NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (key_id, service) REFERENCES managed_api_keys(id, service),
    UNIQUE (key_id, action)
);

CREATE FUNCTION preserve_managed_key_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'API key history is append-only';
END;
$$;

CREATE TRIGGER managed_key_audit_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON managed_api_key_audit
FOR EACH STATEMENT EXECUTE FUNCTION preserve_managed_key_audit();

REVOKE ALL ON managed_api_keys, managed_api_key_audit FROM PUBLIC;

INSERT INTO schema_migrations(version) VALUES ('059_workshop_api_keys')
ON CONFLICT DO NOTHING;

COMMIT;
