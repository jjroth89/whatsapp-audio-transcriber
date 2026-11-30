"""Validation and live PostgreSQL parity tests for legacy `wat_evidence` migration."""
from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from uuid import uuid4

from tests.data_hub.test_conversation_sync_service import A, B, CID, proposal
from whatsapp_transcriber.data_hub.postgres_journal import PostgresJournal

ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = ROOT / "deploy" / "data-hub"
MIGRATION_SQL = DEPLOY_DIR / "migrate_legacy_wat_evidence.sql"
SCHEMA_SQL = DEPLOY_DIR / "postgres_schema.sql"

EXPECTED_TABLES = [
    ("wat_conversation", "conversation"),
    ("wat_command", "conversation_command"),
    ("wat_event", "conversation_event"),
    ("wat_extraction", "conversation_extraction"),
    ("wat_message", "conversation_message"),
    ("wat_message_version", "conversation_message_version"),
    ("wat_import", "conversation_import"),
    ("wat_import_key", "conversation_import_key"),
    ("wat_import_link", "conversation_import_link"),
    ("wat_conflict", "conversation_conflict"),
    ("wat_extraction_link", "conversation_extraction_link"),
    ("wat_enrichment_request", "conversation_enrichment_request"),
    ("wat_checkpoint", "conversation_checkpoint"),
    ("wat_ack", "conversation_ack"),
]


class LegacyMigrationSqlTests(unittest.TestCase):
    def test_migration_script_guards_and_completeness(self):
        sql_text = MIGRATION_SQL.read_text(encoding="utf-8")
        self.assertIn("BEGIN;", sql_text)
        self.assertIn("COMMIT;", sql_text)
        self.assertNotIn("DROP DATABASE", sql_text.upper())
        self.assertNotIn("ALTER DATABASE", sql_text.upper())
        self.assertNotIn("DROP SCHEMA", sql_text.upper())
        self.assertNotIn("DROP TABLE", sql_text.upper())
        self.assertIn("RAISE EXCEPTION", sql_text)
        self.assertIn("EXCEPT ALL", sql_text)
        self.assertIn("REVOKE ALL ON SCHEMA wat_evidence FROM PUBLIC", sql_text)
        self.assertIn("conversation_app", sql_text)
        for old_tbl, new_tbl in EXPECTED_TABLES:
            self.assertIn(f"INSERT INTO conversation_sync.{new_tbl}", sql_text)
            self.assertIn(f"FROM wat_evidence.{old_tbl}", sql_text)
            self.assertIn("ON CONFLICT DO NOTHING", sql_text)

    @unittest.skipUnless(
        os.environ.get("MAS_DATA_HUB_TEST_DSN"),
        "explicit disposable PostgreSQL test DSN required",
    )
    def test_live_legacy_to_conversation_sync_migration_parity(self):
        import psycopg

        dsn = os.environ["MAS_DATA_HUB_TEST_DSN"]
        canonical_sql = SCHEMA_SQL.read_text(encoding="utf-8")
        legacy_sql = canonical_sql
        for old_tbl, new_tbl in sorted(EXPECTED_TABLES, key=lambda pair: -len(pair[1])):
            legacy_sql = re.sub(rf"\b{re.escape(new_tbl)}\b", old_tbl, legacy_sql)
        legacy_sql = legacy_sql.replace("conversation_event_revision", "wat_event_revision")
        legacy_sql = legacy_sql.replace("conversation_extraction_success", "wat_extraction_success")
        legacy_sql = legacy_sql.replace("conversation_event_message", "wat_event_message")
        legacy_sql = legacy_sql.replace("conversation_message_order", "wat_message_order")
        legacy_sql = legacy_sql.replace("conversation_event_attempt", "wat_event_attempt")

        tmp_src_schema = "legacy_src_" + uuid4().hex[:12]
        tmp_dst_schema = "conv_dst_" + uuid4().hex[:12]
        legacy_stage = "wat_stage_" + uuid4().hex[:12]

        with psycopg.connect(dsn) as conn:
            conn.execute(f"CREATE SCHEMA {tmp_src_schema}")
            conn.execute(f"SET LOCAL search_path TO {tmp_src_schema}, pg_catalog")
            conn.execute(canonical_sql)
            conn.execute(f"CREATE SCHEMA {tmp_dst_schema}")
            conn.execute(f"SET LOCAL search_path TO {tmp_dst_schema}, pg_catalog")
            conn.execute(canonical_sql)

        src_journal = PostgresJournal(dsn, tmp_src_schema)
        try:
            src_journal.apply(CID, proposal(A))
            src_journal.apply(CID, proposal(B, 1, "import-2"))
            expected_head = src_journal.head(CID)
            expected_delta = src_journal.delta(CID, 0, expected_head)
            first_msg_id = expected_delta and json_first_msg(expected_delta)
            expected_history = src_journal.history(CID, first_msg_id)
            expected_ack = src_journal.apply(
                CID,
                {
                    "kind": "ack",
                    "consumer": "consumer-1",
                    "base": 0,
                    "target": expected_head,
                    "sha256": expected_delta["sha256"],
                },
            )
            self.assertEqual(expected_ack, expected_head)

            with psycopg.connect(dsn) as conn:
                conn.execute(f"CREATE SCHEMA {legacy_stage}")
                conn.execute(f"SET LOCAL search_path TO {legacy_stage}, pg_catalog")
                conn.execute(legacy_sql)
                for old_tbl, new_tbl in EXPECTED_TABLES:
                    conn.execute(
                        f"INSERT INTO {legacy_stage}.{old_tbl} SELECT * FROM {tmp_src_schema}.{new_tbl}"
                    )

            sql_exec = (
                MIGRATION_SQL.read_text(encoding="utf-8")
                .replace("wat_evidence.", f"{legacy_stage}.")
                .replace("'wat_evidence.", f"'{legacy_stage}.")
                .replace("SCHEMA wat_evidence", f"SCHEMA {legacy_stage}")
                .replace("conversation_sync.", f"{tmp_dst_schema}.")
                .replace("'conversation_sync.", f"'{tmp_dst_schema}.")
                .replace("BEGIN;", "")
                .replace("COMMIT;", "")
            )

            with psycopg.connect(dsn) as conn:
                # Run twice to verify strict idempotency and bidirectional parity assertions.
                conn.execute(sql_exec)
                conn.execute(sql_exec)
                # Confirm PUBLIC has zero schema/table access to staging schema.
                self.assertFalse(
                    conn.execute(
                        "SELECT has_schema_privilege('public', %s, 'USAGE')", (legacy_stage,)
                    ).fetchone()[0]
                )
                self.assertFalse(
                    conn.execute(
                        "SELECT has_table_privilege('public', %s, 'SELECT')",
                        (f"{legacy_stage}.wat_conversation",),
                    ).fetchone()[0]
                )

            dst_journal = PostgresJournal(dsn, tmp_dst_schema)
            try:
                self.assertEqual(dst_journal.head(CID), expected_head)
                self.assertEqual(dst_journal.delta(CID, 0, expected_head), expected_delta)
                self.assertEqual(dst_journal.history(CID, first_msg_id), expected_history)
            finally:
                dst_journal.close()
        finally:
            src_journal.close()
            with psycopg.connect(dsn) as conn:
                for sch in (tmp_src_schema, tmp_dst_schema, legacy_stage):
                    conn.execute(f"DROP SCHEMA IF EXISTS {sch} CASCADE")


def json_first_msg(delta: dict) -> str:
    import json

    return json.loads(delta["body"])["events"][0]["payload"]["message_id"]
