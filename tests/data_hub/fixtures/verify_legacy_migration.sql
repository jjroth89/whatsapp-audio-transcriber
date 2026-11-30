-- Post-migration assertion inside `migrated_sync` confirming parity & staging schema denial.
DO $$
BEGIN
    IF (SELECT revision FROM conversation_sync.conversation WHERE id = '12345678-1234-5678-1234-567812345678') <> 2 THEN
        RAISE EXCEPTION 'migrated conversation revision mismatch';
    END IF;
    IF (SELECT status FROM conversation_sync.conversation_extraction WHERE attempt_id = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa') <> 'success' THEN
        RAISE EXCEPTION 'migrated extraction status mismatch';
    END IF;
    IF (SELECT count(*) FROM conversation_sync.conversation_extraction_link) <> 1 THEN
        RAISE EXCEPTION 'migrated extraction_link count mismatch';
    END IF;
    IF (SELECT revision FROM conversation_sync.conversation_checkpoint WHERE consumer = 'hermes-default') <> 2 THEN
        RAISE EXCEPTION 'migrated checkpoint revision mismatch';
    END IF;
    IF has_schema_privilege('public', 'wat_evidence', 'USAGE') OR has_schema_privilege('conversation_app', 'wat_evidence', 'USAGE') THEN
        RAISE EXCEPTION 'legacy staging schema must not be exposed to PUBLIC or conversation_app';
    END IF;
END
$$;
