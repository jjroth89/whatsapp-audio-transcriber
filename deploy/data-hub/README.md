# Micélio Data Hub — Conversation Sync Deployment & Quickstart

Canonical architecture, onboarding, API, and Hermes integration docs live in
[`jjroth89/micelio-ai-stack/docs/data-hub`](https://github.com/jjroth89/micelio-ai-stack/tree/084759375c1b415ff23e6ca94f5804fd1be78b7f/docs/data-hub).

## Package & CLI Quickstart (`wat-sync`)

Install the WAT producer package with the `wat-sync` entrypoint (`whatsapp-transcribe` standalone CLI remains unchanged):

```bash
pip install -e .
wat-sync --help
```

Set the canonical protected client environment variables (never put secrets into CLI flags, docs, or model context):

- `MAS_DATA_HUB_URL`: HTTPS endpoint (or loopback HTTP for isolated tests)
- `MAS_DATA_HUB_TOKEN`: scoped per-conversation bearer token
- `MAS_DATA_HUB_CF_ACCESS_CLIENT_ID` / `MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET`: optional paired Cloudflare Access Service Auth headers (HTTPS only; redirects refused)

Supported `wat-sync` commands:

1. Check remote revision:
   `wat-sync head --conversation UUID [--json]`
2. Safe local ZIP or directory update (never uploads originals, refuses to overwrite mismatched work-dir state, never sends automatic ack):
   `wat-sync update --conversation UUID --source EXPORT.zip --work-dir ./sync-work [--ocr] [--stt-model-dir PATH]`
3. Resume an interrupted or unconfirmed `update` run cleanly without losing `request_key`:
   `wat-sync update --conversation UUID --work-dir ./sync-work --resume`
4. Low-level explicit workflow (preserved):
   - `wat-sync prepare --conversation UUID --base REV --chat _chat.txt [--media-dir MEDIA] --out pending.json`
   - `wat-sync submit --pending pending.json --receipt receipt.json`
   - `wat-sync extract --pending pending.json --media-dir MEDIA --stage-dir STAGE [--stt-model-dir MODEL] [--ocr]`
   - `wat-sync fetch --conversation UUID --base REV [--target TARGET] --json-out delta.json --markdown-out delta.md`
   - `wat-sync fetch-pages --conversation UUID --base REV [--target TARGET] [--page-size 1000] --out-dir DIR`

## Service Deployment (`compose.yml` + `compose.origin.yml`)

- **Database:** PostgreSQL 16 (`conversation_sync`, owner `conversation_owner`, restricted role `conversation_app` created `NOLOGIN`). Never published on host ports; internal network `data_hub_internal` only.
- **API:** Non-root (`10001:10001`), read-only filesystem, configured via `MAS_DATA_HUB_DATABASE_DSN`, `MAS_DATA_HUB_DB_SCHEMA=conversation_sync`, and `MAS_DATA_HUB_GRANTS_JSON`.
- **Origin Tunnel Alias:** Compose with `-f compose.yml -f compose.origin.yml` using `MAS_DATA_HUB_ORIGIN_NETWORK` and `MAS_DATA_HUB_API_ALIAS` (`mas-data-hub-api` default) so the private alias survives container replacement.
- **Legacy Cutover Migration:** Back up any prior synthetic DB via protected `pg_dump`, restore it into staging schema `wat_evidence` inside `conversation_sync`, and apply `migrate_legacy_wat_evidence.sql`. Never rename or drop the old DB or volume in place.
