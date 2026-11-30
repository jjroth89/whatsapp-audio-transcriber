"""Automated naming and boundary audit against stale active service branding."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN_ACTIVE_IDENTIFIERS = (
    "WAT_EVIDENCE_URL",
    "WAT_EVIDENCE_TOKEN",
    "WAT_DATABASE_DSN",
    "WAT_DB_SCHEMA",
    "WAT_GRANTS_JSON",
    "WAT_CF_ACCESS_CLIENT_ID",
    "WAT_CF_ACCESS_CLIENT_SECRET",
    "WAT_POSTGRES_PASSWORD",
    "WAT_TEST_DSN",
    "evidence_api",
    "evidence_internal",
    "evidence service unavailable",
    "wat-evidence.miceliodigital.com",
    "evidence-service-integration",
)

FORBIDDEN_LEGACY_SCHEMA_TOKENS = (
    "wat_evidence",
    "wat_owner",
    "wat_app",
    "wat_conversation",
    "wat_command",
    "wat_event",
    "wat_extraction",
    "wat_message",
    "wat_import",
    "wat_conflict",
    "wat_enrichment_request",
    "wat_checkpoint",
    "wat_ack",
)

ACTIVE_SCAN_ROOTS = (
    ROOT / "src" / "whatsapp_transcriber" / "data_hub",
    ROOT / "deploy" / "data-hub",
    ROOT / "tests" / "data_hub",
    ROOT / ".github" / "workflows",
)

MIGRATION_ALLOWED_FILES = {
    (ROOT / "deploy" / "data-hub" / "migrate_legacy_wat_evidence.sql").resolve(),
    (ROOT / "deploy" / "data-hub" / "README.md").resolve(),
    (ROOT / "tests" / "data_hub" / "fixtures" / "legacy_9fa71b58_schema.sql").resolve(),
    (ROOT / "tests" / "data_hub" / "fixtures" / "seed_legacy_9fa71b58.sql").resolve(),
    (ROOT / "tests" / "data_hub" / "fixtures" / "verify_legacy_migration.sql").resolve(),
    (ROOT / "tests" / "data_hub" / "test_naming_audit.py").resolve(),
    (ROOT / "tests" / "data_hub" / "test_legacy_migration_sql.py").resolve(),
}


class NamingAuditTests(unittest.TestCase):
    def test_legacy_experimental_paths_removed(self):
        self.assertFalse((ROOT / "experiments" / "reconciliation").exists())
        self.assertFalse(
            (ROOT / ".github" / "workflows" / "evidence-service-integration.yml").exists()
        )

    def test_no_stale_active_service_identifiers(self):
        files = [ROOT / "pyproject.toml"]
        for base in ACTIVE_SCAN_ROOTS:
            for path in sorted(base.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    files.append(path)

        for path in files:
            resolved = path.resolve()
            text = path.read_text(encoding="utf-8")
            for token in FORBIDDEN_ACTIVE_IDENTIFIERS:
                if resolved in MIGRATION_ALLOWED_FILES:
                    continue
                self.assertNotIn(
                    token,
                    text,
                    f"Stale active identifier {token!r} found in {path.relative_to(ROOT)}",
                )
            if resolved not in MIGRATION_ALLOWED_FILES:
                for token in FORBIDDEN_LEGACY_SCHEMA_TOKENS:
                    self.assertIsNone(
                        re.search(rf"\b{re.escape(token)}\b", text),
                        f"Legacy schema identifier {token!r} found in {path.relative_to(ROOT)}",
                    )
