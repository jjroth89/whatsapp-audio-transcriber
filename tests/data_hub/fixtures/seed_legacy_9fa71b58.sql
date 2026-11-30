-- Synthetic seed data for legacy 9fa71b58 `wat_evidence` dump & migration drill.
INSERT INTO wat_evidence.wat_conversation(id, revision, command_count, event_count, journal_bytes)
VALUES ('12345678-1234-5678-1234-567812345678', 2, 2, 2, 128);

INSERT INTO wat_evidence.wat_extraction(conversation_id, attempt_id, key_sha256, status, record)
VALUES (
    '12345678-1234-5678-1234-567812345678',
    'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
    repeat('a', 64),
    'success',
    '{"attempt_id":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","key_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","result":{"status":"success"}}'::jsonb
);

INSERT INTO wat_evidence.wat_message(conversation_id, message_id, created_sequence, current_version, current_observation, stamp)
VALUES (
    '12345678-1234-5678-1234-567812345678',
    'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
    1,
    1,
    '{"content":"Synthetic dump message"}'::jsonb,
    '2026-01-01 10:00:00'
);

INSERT INTO wat_evidence.wat_message_version(conversation_id, message_id, version, observation)
VALUES (
    '12345678-1234-5678-1234-567812345678',
    'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
    1,
    '{"content":"Synthetic dump message"}'::jsonb
);

INSERT INTO wat_evidence.wat_extraction_link(conversation_id, message_id, message_revision, attempt_id)
VALUES (
    '12345678-1234-5678-1234-567812345678',
    'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
    1,
    'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
);

INSERT INTO wat_evidence.wat_checkpoint(conversation_id, consumer, revision, digest)
VALUES ('12345678-1234-5678-1234-567812345678', 'hermes-default', 2, repeat('b', 64));

INSERT INTO wat_evidence.wat_ack(conversation_id, consumer, base, target, digest)
VALUES ('12345678-1234-5678-1234-567812345678', 'hermes-default', 0, 2, repeat('b', 64));
