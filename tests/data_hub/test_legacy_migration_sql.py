"""Validation and live PostgreSQL parity tests for legacy `wat_evidence` migration."""
from __future__ import annotations

import json
import os
import unittest
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from tests.data_hub.test_conversation_sync_service import A, B, CID, proposal
from tests.data_hub.test_native_extraction import key as extraction_key, native_audio
from whatsapp_transcriber.data_hub.native_extraction import normalize_native
from whatsapp_transcriber.data_hub.postgres_journal import PostgresJournal, digest
from whatsapp_transcriber.data_hub.windowed_reconciliation import (
    PARSER_PROJECTION,
    parse_observations,
)

ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = ROOT / "deploy" / "data-hub"
MIGRATION_SQL = DEPLOY_DIR / "migrate_legacy_wat_evidence.sql"
SCHEMA_SQL = DEPLOY_DIR / "postgres_schema.sql"
LEGACY_9FA71B58_SCHEMA = (
    Path(__file__).resolve().parent / "fixtures" / "legacy_9fa71b58_schema.sql"
)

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
        self.assertTrue(LEGACY_9FA71B58_SCHEMA.is_file())
        self.assertIn("CREATE TABLE wat_conversation", LEGACY_9FA71B58_SCHEMA.read_text("utf-8"))

    @unittest.skipUnless(
        os.environ.get("MAS_DATA_HUB_TEST_DSN"),
        "explicit disposable PostgreSQL test DSN required",
    )
    def test_live_legacy_to_conversation_sync_migration_parity(self):
        import psycopg

        dsn = os.environ["MAS_DATA_HUB_TEST_DSN"]
        canonical_sql = SCHEMA_SQL.read_text(encoding="utf-8")
        legacy_sql = LEGACY_9FA71B58_SCHEMA.read_text(encoding="utf-8")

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
            # 1. Initial import with audio attachment (commits rev 1)
            audio_hash = "c" * 64
            chat_1 = (
                "01/01/2026, 10:00 - Ana: Primeiro\n"
                "01/01/2026, 10:01 - Bia: AUD-1.opus (arquivo anexado)\n"
                "01/01/2026, 10:02 - Ana: Final"
            )
            obs_1 = [asdict(r) for r in parse_observations(chat_1, {2: audio_hash})]
            op_1 = {
                "kind": "import",
                "base": 0,
                "request_key": "mig-import-1",
                "source_sha256": digest(chat_1),
                "projection": PARSER_PROJECTION,
                "observations": obs_1,
            }
            r1 = src_journal.apply(CID, op_1)
            audio_mid = r1["new_ids"][1]

            # 2. Enrich audio message (populates extraction, extraction_link, enrichment_request, rev 2)
            ek = extraction_key(CID, audio_hash, "stt")
            enr = src_journal.apply(
                CID,
                {
                    "kind": "enrich",
                    "request_key": "mig-enrich-1",
                    "base": 1,
                    "message_id": audio_mid,
                    "message_revision": 1,
                    "extraction_key": ek,
                    "result": normalize_native("stt", native_audio("Sem aditivo.")),
                    "attempt_id": None,
                },
            )
            self.assertEqual(enr["target"], 2)

            # 3. Conflict import & resolution (populates conflict table + resolution, rev 3 -> 4)
            chat_2 = chat_1.replace("Ana: Final", "Ana: Final revisado")
            obs_2 = [asdict(r) for r in parse_observations(chat_2, {2: audio_hash})]
            r2 = src_journal.apply(
                CID,
                {
                    "kind": "import",
                    "base": 2,
                    "request_key": "mig-import-2",
                    "source_sha256": digest(chat_2),
                    "projection": PARSER_PROJECTION,
                    "observations": obs_2,
                },
            )
            self.assertEqual(len(r2["conflict_ids"]), 1)
            conflict_id = r2["conflict_ids"][0]
            final_mid = r1["new_ids"][2]
            src_journal.apply(
                CID,
                {
                    "kind": "resolve",
                    "conflict_id": conflict_id,
                    "base": 3,
                    "action": "revise",
                    "message_id": final_mid,
                },
            )

            # 4. Consumer ack (populates checkpoint + ack)
            expected_head = src_journal.head(CID)
            expected_delta = src_journal.delta(CID, 0, expected_head)
            expected_ack = src_journal.apply(
                CID,
                {
                    "kind": "ack",
                    "consumer": "hermes-default",
                    "base": 0,
                    "target": expected_head,
                    "sha256": expected_delta["sha256"],
                },
            )
            self.assertEqual(expected_ack, expected_head)
            expected_history = src_journal.history(CID, audio_mid)
            expected_cache = src_journal.cache_lookup(CID, digest(ek))
            self.assertTrue(expected_cache["hit"])

            # Populate verbatim legacy 9fa71b58 schema tables from all 14 recorded fixture tables.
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
                # Run twice to verify strict idempotency and all 14-table bidirectional EXCEPT ALL parity checks.
                conn.execute(sql_exec)
                conn.execute(sql_exec)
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
                self.assertEqual(dst_journal.history(CID, audio_mid), expected_history)
                self.assertEqual(dst_journal.cache_lookup(CID, digest(ek)), expected_cache)
                with dst_journal.connect() as conn:
                    self.assertEqual(
                        conn.execute(
                            "SELECT revision, digest FROM conversation_checkpoint WHERE conversation_id=%s AND consumer=%s",
                            (CID, "hermes-default"),
                        ).fetchone(),
                        (expected_head, expected_delta["sha256"]),
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT count(*) FROM conversation_conflict WHERE conversation_id=%s AND resolution IS NOT NULL",
                            (CID,),
                        ).fetchone()[0],
                        1,
                    )
            finally:
                dst_journal.close()
        finally:
            src_journal.close()
            with psycopg.connect(dsn) as conn:
                for sch in (tmp_src_schema, tmp_dst_schema, legacy_stage):
                    conn.execute(f"DROP SCHEMA IF EXISTS {sch} CASCADE")
