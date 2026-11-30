-- Idempotent guarded migration from a legacy restored `wat_evidence` schema
-- into the fresh `conversation_sync` schema inside the candidate database.
--
-- Safety guarantees:
-- 1. Never renames or drops any existing database, schema, or volume.
-- 2. Preserves every UUID, sequence, revision, JSONB payload, digest, and receipt verbatim.
-- 3. Verifies exact row counts AND bidirectional row/payload parity across all 14 tables.
-- 4. Revokes staging schema/table access from PUBLIC and `conversation_app` runtime role.
--
-- Precondition (run as operator admin `data_hub_admin` after protected pg_dump from old DB):
--   pg_restore --no-owner --no-privileges --role=conversation_owner -U data_hub_admin -d conversation_sync legacy.dump
--   psql -v ON_ERROR_STOP=1 -U data_hub_admin -d conversation_sync -f migrate_legacy_wat_evidence.sql

BEGIN;

DO $$
BEGIN
    IF to_regclass('wat_evidence.wat_conversation') IS NULL THEN
        RAISE EXCEPTION 'staging schema wat_evidence missing; restore legacy dump first';
    END IF;
    IF to_regclass('conversation_sync.conversation') IS NULL THEN
        RAISE EXCEPTION 'target schema conversation_sync missing; run bootstrap schema first';
    END IF;
END
$$;

INSERT INTO conversation_sync.conversation (id, revision, command_count, event_count, journal_bytes)
SELECT id, revision, command_count, event_count, journal_bytes
FROM wat_evidence.wat_conversation
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_command (conversation_id, ordinal, digest, operation, receipt_sha256, receipt)
SELECT conversation_id, ordinal, digest, operation, receipt_sha256, receipt
FROM wat_evidence.wat_command
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_event (conversation_id, sequence, revision, kind, payload)
SELECT conversation_id, sequence, revision, kind, payload
FROM wat_evidence.wat_event
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_extraction (conversation_id, attempt_id, key_sha256, status, record)
SELECT conversation_id, attempt_id, key_sha256, status, record
FROM wat_evidence.wat_extraction
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_message (conversation_id, message_id, created_sequence, current_version, current_observation, stamp)
SELECT conversation_id, message_id, created_sequence, current_version, current_observation, stamp
FROM wat_evidence.wat_message
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_message_version (conversation_id, message_id, version, observation)
SELECT conversation_id, message_id, version, observation
FROM wat_evidence.wat_message_version
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_import (conversation_id, import_id, receipt)
SELECT conversation_id, import_id, receipt
FROM wat_evidence.wat_import
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_import_key (conversation_id, request_key, import_id)
SELECT conversation_id, request_key, import_id
FROM wat_evidence.wat_import_key
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_import_link (conversation_id, import_id, ordinal, message_id)
SELECT conversation_id, import_id, ordinal, message_id
FROM wat_evidence.wat_import_link
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_conflict (conversation_id, conflict_id, record, resolution)
SELECT conversation_id, conflict_id, record, resolution
FROM wat_evidence.wat_conflict
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_extraction_link (conversation_id, message_id, message_revision, attempt_id)
SELECT conversation_id, message_id, message_revision, attempt_id
FROM wat_evidence.wat_extraction_link
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_enrichment_request (conversation_id, request_key, signature, receipt)
SELECT conversation_id, request_key, signature, receipt
FROM wat_evidence.wat_enrichment_request
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_checkpoint (conversation_id, consumer, revision, digest)
SELECT conversation_id, consumer, revision, digest
FROM wat_evidence.wat_checkpoint
ON CONFLICT DO NOTHING;

INSERT INTO conversation_sync.conversation_ack (conversation_id, consumer, base, target, digest)
SELECT conversation_id, consumer, base, target, digest
FROM wat_evidence.wat_ack
ON CONFLICT DO NOTHING;

DO $$
DECLARE
    pairs text[][] := ARRAY[
        ['wat_conversation', 'conversation'],
        ['wat_command', 'conversation_command'],
        ['wat_event', 'conversation_event'],
        ['wat_extraction', 'conversation_extraction'],
        ['wat_message', 'conversation_message'],
        ['wat_message_version', 'conversation_message_version'],
        ['wat_import', 'conversation_import'],
        ['wat_import_key', 'conversation_import_key'],
        ['wat_import_link', 'conversation_import_link'],
        ['wat_conflict', 'conversation_conflict'],
        ['wat_extraction_link', 'conversation_extraction_link'],
        ['wat_enrichment_request', 'conversation_enrichment_request'],
        ['wat_checkpoint', 'conversation_checkpoint'],
        ['wat_ack', 'conversation_ack']
    ];
    src_cnt bigint;
    dst_cnt bigint;
    missing_cnt bigint;
    extra_cnt bigint;
    i int;
BEGIN
    FOR i IN 1..array_length(pairs, 1) LOOP
        EXECUTE format('SELECT count(*) FROM wat_evidence.%I', pairs[i][1]) INTO src_cnt;
        EXECUTE format('SELECT count(*) FROM conversation_sync.%I', pairs[i][2]) INTO dst_cnt;
        IF dst_cnt <> src_cnt THEN
            RAISE EXCEPTION 'row count mismatch for % -> % (% <> %)', pairs[i][1], pairs[i][2], dst_cnt, src_cnt;
        END IF;

        EXECUTE format(
            'SELECT count(*) FROM (SELECT * FROM wat_evidence.%I EXCEPT ALL SELECT * FROM conversation_sync.%I) d',
            pairs[i][1], pairs[i][2]
        ) INTO missing_cnt;
        IF missing_cnt <> 0 THEN
            RAISE EXCEPTION 'forward payload parity mismatch for % -> % (% rows missing)', pairs[i][1], pairs[i][2], missing_cnt;
        END IF;

        EXECUTE format(
            'SELECT count(*) FROM (SELECT * FROM conversation_sync.%I EXCEPT ALL SELECT * FROM wat_evidence.%I) d',
            pairs[i][2], pairs[i][1]
        ) INTO extra_cnt;
        IF extra_cnt <> 0 THEN
            RAISE EXCEPTION 'reverse payload parity mismatch for % -> % (% unexpected rows)', pairs[i][1], pairs[i][2], extra_cnt;
        END IF;
    END LOOP;
END
$$;

-- Ensure legacy staging schema and tables remain inaccessible to PUBLIC and runtime app role.
REVOKE ALL ON SCHEMA wat_evidence FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA wat_evidence FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'conversation_app') THEN
        EXECUTE 'REVOKE ALL ON SCHEMA wat_evidence FROM conversation_app';
        EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA wat_evidence FROM conversation_app';
    END IF;
END
$$;

COMMIT;
