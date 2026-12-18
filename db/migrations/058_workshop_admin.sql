BEGIN;

-- The operator provisions a time-limited digest out of band. Claiming it
-- binds the single Workshop owner to an existing, verified customer account.
CREATE TABLE workshop_owner (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    account_id uuid REFERENCES customer_accounts(customer_account_id),
    claimed_at timestamptz,
    invite_hash bytea CHECK (octet_length(invite_hash) = 32),
    invite_expires_at timestamptz,
    CHECK ((account_id IS NULL) = (claimed_at IS NULL)),
    CHECK ((invite_hash IS NULL) = (invite_expires_at IS NULL)),
    CHECK (account_id IS NULL OR invite_hash IS NULL)
);
INSERT INTO workshop_owner DEFAULT VALUES;

CREATE TABLE workshop_site_revisions (
    version bigint PRIMARY KEY CHECK (version >= 0),
    heading text NOT NULL CHECK (char_length(heading) BETWEEN 1 AND 80),
    description text NOT NULL CHECK (char_length(description) BETWEEN 1 AND 200),
    notice text NOT NULL CHECK (char_length(notice) <= 240),
    published_by uuid REFERENCES customer_accounts(customer_account_id),
    published_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((version = 0) = (published_by IS NULL))
);
INSERT INTO workshop_site_revisions(version, heading, description, notice)
VALUES (0, 'Workshop manuals', 'Find repair procedures, diagrams and service schedules for your vehicle.', '');

INSERT INTO schema_migrations(version) VALUES ('058_workshop_admin')
ON CONFLICT DO NOTHING;

COMMIT;
