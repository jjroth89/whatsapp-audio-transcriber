-- Apply only to a dedicated WAT application database/schema, never Coolify's control DB.
-- Schema selection and role grants are deployment-operator responsibilities.
CREATE TABLE wat_conversation (
    id uuid PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    command_count bigint NOT NULL DEFAULT 0 CHECK (command_count >= 0),
    event_count bigint NOT NULL DEFAULT 0 CHECK (event_count >= 0),
    journal_bytes bigint NOT NULL DEFAULT 0 CHECK (journal_bytes >= 0)
);
CREATE TABLE wat_command (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    ordinal bigint NOT NULL CHECK (ordinal > 0),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    operation jsonb NOT NULL CHECK (jsonb_typeof(operation) = 'object'),
    receipt_sha256 text NOT NULL CHECK (receipt_sha256 ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL,
    PRIMARY KEY (conversation_id, ordinal),
    UNIQUE (conversation_id, digest)
);
CREATE TABLE wat_event (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    sequence bigint NOT NULL CHECK (sequence > 0),
    revision bigint NOT NULL CHECK (revision > 0),
    kind text NOT NULL CHECK (kind IN ('new', 'conflict', 'revision', 'link', 'enrichment')),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    PRIMARY KEY (conversation_id, sequence)
);
CREATE INDEX wat_event_revision ON wat_event(conversation_id, revision, sequence);
-- Deliberately no bytea, large object, archive, file path, or binary upload column.

CREATE TABLE wat_extraction (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    attempt_id uuid NOT NULL,
    key_sha256 text NOT NULL CHECK (key_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('success', 'partial', 'failed')),
    record jsonb NOT NULL CHECK (jsonb_typeof(record) = 'object'),
    PRIMARY KEY (conversation_id, attempt_id)
);
CREATE UNIQUE INDEX wat_extraction_success ON wat_extraction(conversation_id,key_sha256)
    WHERE status='success';

CREATE INDEX wat_event_message ON wat_event(conversation_id,(payload->>'message_id'),sequence);
