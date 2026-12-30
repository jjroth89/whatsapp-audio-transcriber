"""Operator-only database administration CLI for Phase 2 authorization.

Manages principals, conversation grants, and idempotent migration of legacy
`MAS_DATA_HUB_GRANTS_JSON` entries directly against PostgreSQL. Never accepts
raw bearer tokens on the command line and never prints raw tokens or DSNs.
"""
from __future__ import annotations

import argparse
import json
import os
from hashlib import sha256
from uuid import UUID

from whatsapp_transcriber.data_hub.postgres_journal import (
    PostgresJournal,
    canonical,
    hash_value,
)

PRODUCER_ONLY_PERMISSIONS = frozenset({"import", "enrich", "cache", "resolve"})


def _resolve_token_sha256(token_sha256: str | None, token_env: str | None) -> str:
    if bool(token_sha256) == bool(token_env):
        raise ValueError("specify exactly one of --token-sha256 or --token-env")
    if token_sha256 is not None:
        return hash_value(token_sha256)
    raw = os.environ.get(token_env or "", "")
    if not raw or "\n" in raw or "\r" in raw:
        raise ValueError("token environment variable missing or invalid")
    return sha256(raw.encode("utf-8")).hexdigest()


def _parse_permissions(raw: str) -> list[str]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("at least one permission is required")
    return parts


def _open_journal(schema_override: str | None = None) -> PostgresJournal:
    dsn = os.environ.get("MAS_DATA_HUB_ADMIN_DATABASE_DSN") or os.environ.get(
        "MAS_DATA_HUB_DATABASE_DSN"
    )
    if not dsn:
        raise ValueError("MAS_DATA_HUB_ADMIN_DATABASE_DSN or MAS_DATA_HUB_DATABASE_DSN required")
    schema = schema_override or os.environ.get("MAS_DATA_HUB_DB_SCHEMA", "conversation_sync")
    return PostgresJournal(dsn, schema)


def _import_legacy_grants(journal: PostgresJournal, raw_json: str) -> dict:
    from whatsapp_transcriber.data_hub.conversation_sync_api import grants_from_json

    legacy = grants_from_json(raw_json)
    by_token: dict[str, list] = {}
    for g in legacy:
        by_token.setdefault(g.token_sha256, []).append(g)

    principals_out = []
    grants_out = []
    for thash in sorted(by_token):
        entries = by_token[thash]
        all_perms = set()
        consumer_names = set()
        for entry in entries:
            all_perms.update(entry.permissions)
            if entry.consumer:
                consumer_names.add(entry.consumer)
        if len(consumer_names) > 1:
            raise ValueError("legacy token bound to multiple consumer names")
        role = "producer" if (all_perms & PRODUCER_ONLY_PERMISSIONS) else "consumer"
        consumer = next(iter(consumer_names), None)
        label = f"legacy-{role}-{thash[:12]}"
        principal = journal.create_principal(
            thash,
            role,
            label,
            consumer=consumer,
            metadata={"imported_from": "legacy_grants_json"},
        )
        principals_out.append(principal)
        for entry in entries:
            grant = journal.grant_conversation(
                principal["principal_id"],
                entry.conversation_id,
                sorted(entry.permissions),
                consumer=entry.consumer,
            )
            grants_out.append(grant)
    return {"principals": principals_out, "grants": grants_out}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m whatsapp_transcriber.data_hub.auth_admin",
        description="Operator-only PostgreSQL authorization administration for Micelio Data Hub.",
    )
    parser.add_argument("--schema", default=None, help="Target PostgreSQL schema (default: conversation_sync).")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create-principal", help="Register a principal by token SHA-256 or env var.")
    p.add_argument("--role", choices=("producer", "consumer", "admin"), required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--token-sha256", default=None)
    p.add_argument("--token-env", default=None)
    p.add_argument("--consumer", default=None)
    p.add_argument("--principal-id", default=None)
    p.add_argument("--metadata-json", default=None)

    p = sub.add_parser("revoke-principal", help="Immediately revoke a principal.")
    p.add_argument("--principal-id", required=True)

    p = sub.add_parser("grant", help="Grant explicit conversation permissions to a principal.")
    p.add_argument("--principal-id", required=True)
    p.add_argument("--conversation", required=True)
    p.add_argument("--permissions", required=True, help="Comma-separated permissions.")
    p.add_argument("--consumer", default=None)

    p = sub.add_parser("revoke-grant", help="Revoke a principal's grant on a conversation.")
    p.add_argument("--principal-id", required=True)
    p.add_argument("--conversation", required=True)

    sub.add_parser("list-principals", help="List registered principals (hashes only).")

    p = sub.add_parser("list-grants", help="List conversation grants.")
    p.add_argument("--conversation", default=None)
    p.add_argument("--principal-id", default=None)

    p = sub.add_parser(
        "import-legacy-grants",
        help="Idempotently import MAS_DATA_HUB_GRANTS_JSON entries into PostgreSQL auth tables.",
    )
    p.add_argument("--grants-env", default="MAS_DATA_HUB_GRANTS_JSON")

    return parser


def main(argv: list[str] | None = None, *, journal: PostgresJournal | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    owns_journal = journal is None
    try:
        if journal is None:
            journal = _open_journal(args.schema)

        if args.command == "create-principal":
            thash = _resolve_token_sha256(args.token_sha256, args.token_env)
            meta = json.loads(args.metadata_json) if args.metadata_json is not None else None
            result = journal.create_principal(
                thash,
                args.role,
                args.label,
                consumer=args.consumer,
                metadata=meta,
                principal_id=args.principal_id,
            )
        elif args.command == "revoke-principal":
            result = journal.revoke_principal(str(UUID(args.principal_id)))
        elif args.command == "grant":
            result = journal.grant_conversation(
                str(UUID(args.principal_id)),
                str(UUID(args.conversation)),
                _parse_permissions(args.permissions),
                consumer=args.consumer,
            )
        elif args.command == "revoke-grant":
            result = journal.revoke_grant(
                str(UUID(args.principal_id)),
                str(UUID(args.conversation)),
            )
        elif args.command == "list-principals":
            result = {"principals": journal.list_principals()}
        elif args.command == "list-grants":
            result = {
                "grants": journal.list_grants(
                    conversation_id=args.conversation,
                    principal_id=args.principal_id,
                )
            }
        elif args.command == "import-legacy-grants":
            raw_json = os.environ.get(args.grants_env, "")
            if not raw_json.strip():
                raise ValueError("legacy grants environment variable is empty")
            result = _import_legacy_grants(journal, raw_json)
        else:
            raise ValueError("unknown command")
        print(canonical(result))
    except Exception as exc:
        if type(exc) in (ValueError, PermissionError, RuntimeError):
            parser.exit(1, f"auth-admin failed: {type(exc).__name__}: {exc}\n")
        parser.exit(1, f"auth-admin failed: {type(exc).__name__}\n")
    finally:
        if owns_journal and journal is not None and hasattr(journal, "close"):
            journal.close()


if __name__ == "__main__":
    main()
