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

## Database-Backed Authorization & Dynamic Provisioning (Phase 2)

Phase 2 adds three tables (`conversation_principal`, `conversation_metadata`, `conversation_grant`) without altering existing journal tables or legacy migration parity. Existing `MAS_DATA_HUB_GRANTS_JSON` entries continue to work alongside database grants during migration, while database principal revocation strictly overrides legacy env grants for the same token hash.

### Upgrade & Operator Seeding Workflow (Synthetic Example)

1. Apply the idempotent schema upgrade on an existing pre-Phase-2 database:
   ```bash
   psql -v ON_ERROR_STOP=1 -U data_hub_admin -d conversation_sync \
     -c "SET search_path TO conversation_sync, pg_catalog;" -f deploy/data-hub/migrate_auth_v2.sql
   ```
2. Register principals using token SHA-256 hashes or protected environment variables (never pass raw tokens as CLI arguments):
   ```bash
   # Producer principal (can create new conversations and manage only its own newly created ones)
   python -m whatsapp_transcriber.data_hub.auth_admin create-principal \
     --role producer --label synthetic-producer --token-env PRODUCER_TOKEN

   # Consumer principal (read / consumer-bound ack only; cannot create or mutate conversations)
   python -m whatsapp_transcriber.data_hub.auth_admin create-principal \
     --role consumer --label synthetic-consumer --consumer consumer-alpha --token-env CONSUMER_TOKEN
   ```
3. Optionally migrate existing `MAS_DATA_HUB_GRANTS_JSON` grants idempotently:
   ```bash
   python -m whatsapp_transcriber.data_hub.auth_admin import-legacy-grants --grants-env MAS_DATA_HUB_GRANTS_JSON
   ```
4. Grant or revoke explicit access on pre-existing or newly provisioned conversations (admin-only):
   ```bash
   python -m whatsapp_transcriber.data_hub.auth_admin grant \
     --principal-id <CONSUMER_UUID> --conversation <CONVERSATION_UUID> --permissions read,ack --consumer consumer-alpha
   python -m whatsapp_transcriber.data_hub.auth_admin revoke-grant \
     --principal-id <CONSUMER_UUID> --conversation <CONVERSATION_UUID>
   python -m whatsapp_transcriber.data_hub.auth_admin revoke-principal --principal-id <PRINCIPAL_UUID>
   ```
5. Once DB grants are seeded and verified, `MAS_DATA_HUB_GRANTS_JSON` may be left empty so new conversations provisioned via `POST /v1/conversations` require zero env-var edits or redeploys.

## Persistent Windows Producer CLI, DPAPI Credentials & Aliases (Phase 3)

For a persistent local producer install (with local OCR/PDF support, keeping Hermes/CI on `pip install --no-deps -e .`):

```bash
pip install -e ".[producer]"
# Optional GPU STT support:
pip install -e ".[producer,cuda]"
```

- **Persistent State Directory:** Defaults to `%LOCALAPPDATA%\wat-sync` on Windows and `$XDG_CONFIG_HOME/wat-sync` (or `~/.config/wat-sync`) on POSIX. Override with `WAT_SYNC_STATE_DIR` or `--state-dir`. Stores per-conversation `date_order` settings (`conversations/<uuid>.json`), local aliases (`aliases.json`), and the default Windows DPAPI credentials file (`credentials.dpapi`).
- **Native Windows DPAPI Credentials (Zero Extra Deps):** Store credentials encrypted under the current Windows user scope from environment variables or stdin JSON (never CLI arguments or receipts):
  ```powershell
  wat-sync auth store
  # Or from JSON on stdin (must contain MAS_DATA_HUB_URL, MAS_DATA_HUB_TOKEN, optional CF Access pair):
  Get-Content synthetic-creds.json | wat-sync auth store --from-stdin-json
  ```
  `wat-sync` checks `--credentials-file` / `WAT_SYNC_DPAPI_FILE`, then `MAS_DATA_HUB_*` environment variables, then `<state-dir>\credentials.dpapi` on Windows (full env-var fallback on POSIX/CI).
- **Conversation Aliases & Ergonomics:**
  ```bash
  wat-sync conversations list
  wat-sync conversations create --name "Synthetic Group"
  wat-sync update --name "Synthetic Group" --create --source EXPORT.zip --work-dir ./sync-work
  ```
  `--name` resolves locally from `aliases.json` or unambiguously from authorized remote conversations (duplicate remote labels fail cleanly instead of guessing).
- **Separated Media & Preview Flags on `wat-sync update`:**
  - `--text-only`: Skip OCR/STT media processing entirely (cannot be combined with `--ocr` or `--stt-model-dir`).
  - `--clean-media`: Remove temporary staged copies (`work_dir/source/media` and `work_dir/stage`) only after commit, extraction, and verified delta generation complete (`status == "completed"`). Originals and text-only receipts/deltas remain intact; failed/incomplete runs preserve staged media for `--resume`.
  - `--dry-run`: Parse and reconcile locally, reporting planned action (`create` vs `update`), resolved `date_order`, system-event normalizations, and media counts with zero remote writes and zero deletions.

## Shared Skill & End-to-End Acceptance Checklist (WAT #9 Phase 4)

The portable thin agent skill lives at [`skills/wat-sync/SKILL.md`](../../skills/wat-sync/SKILL.md) (covering both Windows producer mode and Hermes read-only consumer mode without duplicating CLI logic).

All five WAT #9 minimum acceptance gates are verified end-to-end against strictly synthetic data (both in-memory and real PostgreSQL + live HTTP) in [`tests/data_hub/test_wat_sync_e2e_acceptance.py`](../../tests/data_hub/test_wat_sync_e2e_acceptance.py):

1. **Zero-redeploy onboarding:** `wat-sync update --name ... --create` provisions a new conversation and auto-grants producer scopes with empty `MAS_DATA_HUB_GRANTS_JSON`.
2. **Zero-duplicate repeat import:** Re-running `wat-sync update` on the same export replays the original receipt idempotently (`import_id` and `current_revision` unchanged, zero duplicate `new` events).
3. **Isolation & least privilege:** Unrelated producers receive HTTP 403; consumers are denied conversation creation and producer writes, and read verified deltas only after an explicit admin grant.
4. **Date-format & system-event hardening:** Both MDY (2-digit year) and DMY (4-digit year) exports plus bounded system-event timestamp inversions preserve original ordinals and OCR/audio attachment SHA-256 hashes, report normalizations in receipts/summaries, and reuse persisted `date_order` on ambiguous deltas.
5. **Safe cleanup:** `--clean-media` removes temporary staged media after verified completion while leaving original export archives and text-only receipts/deltas untouched.
