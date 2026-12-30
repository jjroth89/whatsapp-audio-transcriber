-- Idempotent upgrade migration for WAT #9 Phase 2:
-- adds database-backed principals, conversation metadata, and scoped grants
-- without modifying existing journal tables or breaking legacy migration parity.
--
-- Usage (as operator admin `data_hub_admin` or schema owner):
--   psql -v ON_ERROR_STOP=1 -U data_hub_admin -d conversation_sync \
--     -c "SET search_path TO conversation_sync, pg_catalog;" -f migrate_auth_v2.sql

BEGIN;

DO $$
BEGIN
    IF to_regclass('conversation') IS NULL AND to_regclass('conversation_sync.conversation') IS NOT NULL THEN
        PERFORM set_config('search_path', 'conversation_sync, pg_catalog', true);
    END IF;
    IF to_regclass('conversation') IS NULL THEN
        RAISE EXCEPTION 'base conversation table missing; verify search_path and bootstrap schema first';
    END IF;
END
$$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'conversation_owner')
       AND pg_has_role(current_user, 'conversation_owner', 'MEMBER') THEN
        EXECUTE 'SET LOCAL ROLE conversation_owner';
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS conversation_principal (
    principal_id uuid PRIMARY KEY,
    token_sha256 text NOT NULL UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    role text NOT NULL CHECK (role IN ('producer', 'consumer', 'admin')),
    label text NOT NULL CHECK (btrim(label) <> '' AND char_length(label) <= 256),
    consumer text CHECK (consumer IS NULL OR (btrim(consumer) <> '' AND char_length(consumer) <= 256)),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);

CREATE TABLE IF NOT EXISTS conversation_metadata (
    conversation_id uuid PRIMARY KEY REFERENCES conversation(id),
    label text NOT NULL CHECK (btrim(label) <> '' AND char_length(label) <= 256),
    owner_principal_id uuid NOT NULL REFERENCES conversation_principal(principal_id),
    idempotency_key text NOT NULL CHECK (btrim(idempotency_key) <> '' AND char_length(idempotency_key) <= 256),
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (owner_principal_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS conversation_grant (
    principal_id uuid NOT NULL REFERENCES conversation_principal(principal_id),
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    permissions text[] NOT NULL CHECK (
        cardinality(permissions) > 0
        AND permissions <@ ARRAY['read', 'import', 'enrich', 'cache', 'resolve', 'ack']::text[]
    ),
    consumer text CHECK (consumer IS NULL OR (btrim(consumer) <> '' AND char_length(consumer) <= 256)),
    granted_at timestamptz NOT NULL DEFAULT now(),
    granted_by_principal_id uuid REFERENCES conversation_principal(principal_id),
    PRIMARY KEY (principal_id, conversation_id),
    CHECK (NOT ('ack' = ANY(permissions)) OR consumer IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS conversation_grant_conversation ON conversation_grant(conversation_id);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'conversation_app') THEN
        EXECUTE 'GRANT SELECT, INSERT ON conversation_principal TO conversation_app';
        EXECUTE 'GRANT UPDATE (label, consumer, metadata, revoked_at) ON conversation_principal TO conversation_app';
        EXECUTE 'GRANT SELECT, INSERT ON conversation_metadata TO conversation_app';
        EXECUTE 'GRANT SELECT, INSERT, DELETE ON conversation_grant TO conversation_app';
        EXECUTE 'GRANT UPDATE (permissions, consumer, granted_at, granted_by_principal_id) ON conversation_grant TO conversation_app';
    END IF;
END
$$;

RESET ROLE;

COMMIT;
