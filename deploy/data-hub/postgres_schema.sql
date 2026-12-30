-- Apply only to a dedicated Micélio Data Hub Conversation Sync schema, never Coolify's control DB.
-- Schema selection and role grants are deployment-operator responsibilities.
CREATE TABLE conversation (
    id uuid PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    command_count bigint NOT NULL DEFAULT 0 CHECK (command_count >= 0),
    event_count bigint NOT NULL DEFAULT 0 CHECK (event_count >= 0),
    journal_bytes bigint NOT NULL DEFAULT 0 CHECK (journal_bytes >= 0)
);
CREATE TABLE conversation_command (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    ordinal bigint NOT NULL CHECK (ordinal > 0),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    operation jsonb NOT NULL CHECK (jsonb_typeof(operation) = 'object'),
    receipt_sha256 text NOT NULL CHECK (receipt_sha256 ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL,
    PRIMARY KEY (conversation_id, ordinal),
    UNIQUE (conversation_id, digest)
);
CREATE TABLE conversation_event (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    sequence bigint NOT NULL CHECK (sequence > 0),
    revision bigint NOT NULL CHECK (revision > 0),
    kind text NOT NULL CHECK (kind IN ('new', 'conflict', 'revision', 'link', 'enrichment')),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    PRIMARY KEY (conversation_id, sequence)
);
CREATE INDEX conversation_event_revision ON conversation_event(conversation_id, revision, sequence);
-- Deliberately no bytea, large object, archive, file path, or binary upload column.

CREATE TABLE conversation_extraction (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    attempt_id uuid NOT NULL,
    key_sha256 text NOT NULL CHECK (key_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('success', 'partial', 'failed')),
    record jsonb NOT NULL CHECK (jsonb_typeof(record) = 'object'),
    PRIMARY KEY (conversation_id, attempt_id)
);
CREATE UNIQUE INDEX conversation_extraction_success ON conversation_extraction(conversation_id, key_sha256)
    WHERE status='success';

CREATE INDEX conversation_event_message ON conversation_event(conversation_id, (payload->>'message_id'), sequence);

-- Indexed materialized state, committed in the same transaction as the audit journal.
CREATE TABLE conversation_message (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    message_id uuid NOT NULL,
    created_sequence bigint NOT NULL CHECK (created_sequence > 0),
    current_version bigint NOT NULL CHECK (current_version > 0),
    current_observation jsonb NOT NULL CHECK (jsonb_typeof(current_observation)='object'),
    stamp text NOT NULL,
    PRIMARY KEY (conversation_id, message_id)
);
CREATE INDEX conversation_message_order ON conversation_message(conversation_id, stamp, created_sequence);
CREATE TABLE conversation_message_version (
    conversation_id uuid NOT NULL,
    message_id uuid NOT NULL,
    version bigint NOT NULL CHECK (version > 0),
    observation jsonb NOT NULL CHECK (jsonb_typeof(observation)='object'),
    PRIMARY KEY (conversation_id, message_id, version),
    FOREIGN KEY (conversation_id, message_id) REFERENCES conversation_message(conversation_id, message_id)
);
CREATE TABLE conversation_import (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    import_id text NOT NULL CHECK (import_id ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL,
    PRIMARY KEY (conversation_id, import_id)
);
CREATE TABLE conversation_import_key (
    conversation_id uuid NOT NULL,
    request_key text NOT NULL,
    import_id text NOT NULL,
    PRIMARY KEY (conversation_id, request_key),
    FOREIGN KEY (conversation_id, import_id) REFERENCES conversation_import(conversation_id, import_id)
);
CREATE TABLE conversation_import_link (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    import_id text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    message_id uuid NOT NULL,
    PRIMARY KEY (conversation_id, import_id, ordinal),
    UNIQUE (conversation_id, import_id, message_id),
    FOREIGN KEY (conversation_id, message_id) REFERENCES conversation_message(conversation_id, message_id),
    FOREIGN KEY (conversation_id, import_id) REFERENCES conversation_import(conversation_id, import_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE conversation_conflict (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    conflict_id uuid NOT NULL,
    record jsonb NOT NULL CHECK (jsonb_typeof(record)='object'),
    resolution jsonb,
    PRIMARY KEY (conversation_id, conflict_id)
);
CREATE TABLE conversation_extraction_link (
    conversation_id uuid NOT NULL,
    message_id uuid NOT NULL,
    message_revision bigint NOT NULL,
    attempt_id uuid NOT NULL,
    PRIMARY KEY (conversation_id, message_id, message_revision, attempt_id),
    FOREIGN KEY (conversation_id, message_id, message_revision) REFERENCES conversation_message_version(conversation_id, message_id, version),
    FOREIGN KEY (conversation_id, attempt_id) REFERENCES conversation_extraction(conversation_id, attempt_id)
);
CREATE TABLE conversation_enrichment_request (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    request_key text NOT NULL,
    signature text NOT NULL CHECK (signature ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL,
    PRIMARY KEY (conversation_id, request_key)
);
CREATE TABLE conversation_checkpoint (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    consumer text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (conversation_id, consumer)
);
CREATE TABLE conversation_ack (
    conversation_id uuid NOT NULL REFERENCES conversation(id),
    consumer text NOT NULL,
    base bigint NOT NULL CHECK (base >= 0),
    target bigint NOT NULL CHECK (target > base),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (conversation_id, consumer, base, target)
);
-- Used to stream the immutable extraction set for a revision range.
CREATE INDEX conversation_event_attempt ON conversation_event(conversation_id, revision, (payload->>'attempt_id')) WHERE kind='enrichment';

-- Phase 2: Database-backed authorization and dynamic conversation provisioning.
-- Kept in separate tables so existing `conversation` row parity with legacy migrations is unchanged.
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
