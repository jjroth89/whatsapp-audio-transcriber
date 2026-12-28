# Micélio Data Hub — Conversation Sync Deployment & Quickstart

> **Infrastructure note:** This deployment layout (`MAS_DATA_HUB_*` naming, Coolify external network hooks, Cloudflare Access service-token edge auth, and links to the private `micelio-ai-stack` repository) reflects the maintainer's personal reference infrastructure. Generalizing this stack for turnkey, standalone public self-hosting is planned for a future release — see [WAT #7](https://github.com/jjroth89/whatsapp-audio-transcriber/issues/7).

Canonical architecture, onboarding, API, and Hermes integration docs live in
[`jjroth89/micelio-ai-stack/docs/data-hub`](https://github.com/jjroth89/micelio-ai-stack/tree/084759375c1b415ff23e6ca94f5804fd1be78b7f/docs/data-hub).

## Minimal Client Install & Quickstart (`wat-sync`)

For read-only consumers (e.g. granted Hermes profiles), install only the lightweight package dependencies with zero ML/GPU or server extras:

```bash
pip install --no-deps -e .
wat-sync --help
```

Set the canonical protected client environment variables (never put secrets into CLI flags, docs, or model context):

- `MAS_DATA_HUB_URL`: HTTPS endpoint (or loopback HTTP for isolated tests)
- `MAS_DATA_HUB_TOKEN`: scoped per-conversation bearer token
- `MAS_DATA_HUB_CF_ACCESS_CLIENT_ID` / `MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET`: optional paired Cloudflare Access Service Auth headers (HTTPS only; redirects refused)

Supported `wat-sync` commands:

1. Check remote revision:
   `wat-sync head --conversation UUID [--json]`
2. Read-only verified delta retrieval:
   - `wat-sync fetch --conversation UUID --base REV [--target TARGET] --json-out delta.json --markdown-out delta.md`
   - `wat-sync fetch-pages --conversation UUID --base REV [--target TARGET] [--page-size 1000] --out-dir DIR`
3. Safe local ZIP or directory update (never uploads originals, refuses to overwrite mismatched work-dir state, never sends automatic ack):
   `wat-sync update --conversation UUID --source EXPORT.zip --work-dir ./sync-work [--ocr] [--stt-model-dir PATH]`
4. Resume an interrupted or unconfirmed `update` run cleanly without losing `request_key`, saved processing options, or pinned delta range:
   `wat-sync update --conversation UUID --work-dir ./sync-work --resume`
5. Low-level explicit workflow (preserved):
   - `wat-sync prepare --conversation UUID --base REV --chat _chat.txt [--media-dir MEDIA] --out pending.json`
   - `wat-sync submit --pending pending.json --receipt receipt.json`
   - `wat-sync extract --pending pending.json --media-dir MEDIA --stage-dir STAGE [--stt-model-dir MODEL] [--ocr]`

## Shared PostgreSQL Role Isolation & Deployment (`compose.yml` + `compose.origin.yml`)

- **Operator-Only Cluster Admin vs Per-Project Roles:** `POSTGRES_USER=data_hub_admin` (`MAS_DATA_HUB_ADMIN_PASSWORD`) is reserved strictly for operator administration and provisioning. `bootstrap-db.sh` revokes `PUBLIC` `CONNECT`/`TEMPORARY` across `postgres`, `template1`, and project DBs, and provisions dedicated non-superuser roles (`NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT`): `conversation_owner` (owns `conversation_sync` DB/schema) and `conversation_app` (`NOLOGIN` runtime role enabled via protected operator secret injection). Future onboarded MAS projects must receive their own distinct `<project>_owner`, `<project>_app`, and logical DB.
- **Zero Public Ports & Persistent Origin Alias:** Compose with `-f compose.yml -f compose.origin.yml` using `MAS_DATA_HUB_ORIGIN_NETWORK` and `MAS_DATA_HUB_API_ALIAS` (`mas-data-hub-api` default) so the private alias survives container replacement while keeping `db` strictly on `data_hub_internal`.
- **Legacy Cutover Migration (Operator Dump Acceptance Mandatory):** Synthetic CI verifies `migrate_legacy_wat_evidence.sql` against the verbatim `9fa71b58` schema, bidirectional `EXCEPT ALL` payload parity across all 14 tables, and `PUBLIC` isolation. Operator acceptance against the actual protected legacy `pg_dump` remains mandatory before retiring any legacy route: never rename or drop the old DB/volume; restore with `pg_restore --no-owner --no-privileges --role=conversation_owner -U data_hub_admin -d conversation_sync legacy.dump` and run `migrate_legacy_wat_evidence.sql`.
