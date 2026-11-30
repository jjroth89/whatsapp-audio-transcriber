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

-- Indexed materialized state, committed in the same transaction as the audit journal.
CREATE TABLE wat_message (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    message_id uuid NOT NULL,
    created_sequence bigint NOT NULL CHECK (created_sequence > 0),
    current_version bigint NOT NULL CHECK (current_version > 0),
    current_observation jsonb NOT NULL CHECK (jsonb_typeof(current_observation)='object'),
    stamp text NOT NULL,
    PRIMARY KEY (conversation_id,message_id)
);
CREATE INDEX wat_message_order ON wat_message(conversation_id,stamp,created_sequence);
CREATE TABLE wat_message_version (
    conversation_id uuid NOT NULL,
    message_id uuid NOT NULL,
    version bigint NOT NULL CHECK (version > 0),
    observation jsonb NOT NULL CHECK (jsonb_typeof(observation)='object'),
    PRIMARY KEY (conversation_id,message_id,version),
    FOREIGN KEY (conversation_id,message_id) REFERENCES wat_message(conversation_id,message_id)
);
CREATE TABLE wat_import (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    import_id text NOT NULL CHECK (import_id ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL,
    PRIMARY KEY (conversation_id,import_id)
);
CREATE TABLE wat_import_key (
    conversation_id uuid NOT NULL,
    request_key text NOT NULL,
    import_id text NOT NULL,
    PRIMARY KEY (conversation_id,request_key),
    FOREIGN KEY (conversation_id,import_id) REFERENCES wat_import(conversation_id,import_id)
);
CREATE TABLE wat_import_link (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    import_id text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    message_id uuid NOT NULL,
    PRIMARY KEY (conversation_id,import_id,ordinal),
    UNIQUE (conversation_id,import_id,message_id),
    FOREIGN KEY (conversation_id,message_id) REFERENCES wat_message(conversation_id,message_id),
    FOREIGN KEY (conversation_id,import_id) REFERENCES wat_import(conversation_id,import_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE wat_conflict (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    conflict_id uuid NOT NULL,
    record jsonb NOT NULL CHECK (jsonb_typeof(record)='object'),
    resolution jsonb,
    PRIMARY KEY (conversation_id,conflict_id)
);
CREATE TABLE wat_extraction_link (
    conversation_id uuid NOT NULL,
    message_id uuid NOT NULL,
    message_revision bigint NOT NULL,
    attempt_id uuid NOT NULL,
    PRIMARY KEY (conversation_id,message_id,message_revision,attempt_id),
    FOREIGN KEY (conversation_id,message_id,message_revision) REFERENCES wat_message_version(conversation_id,message_id,version),
    FOREIGN KEY (conversation_id,attempt_id) REFERENCES wat_extraction(conversation_id,attempt_id)
);
CREATE TABLE wat_enrichment_request (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    request_key text NOT NULL,
    signature text NOT NULL CHECK (signature ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL,
    PRIMARY KEY (conversation_id,request_key)
);
CREATE TABLE wat_checkpoint (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    consumer text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (conversation_id,consumer)
);
CREATE TABLE wat_ack (
    conversation_id uuid NOT NULL REFERENCES wat_conversation(id),
    consumer text NOT NULL,
    base bigint NOT NULL CHECK (base >= 0),
    target bigint NOT NULL CHECK (target > base),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (conversation_id,consumer,base,target)
);
-- Used to stream the immutable extraction set for a revision range.
CREATE INDEX wat_event_attempt ON wat_event(conversation_id,revision,(payload->>'attempt_id')) WHERE kind='enrichment';
