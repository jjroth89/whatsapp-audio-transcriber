---
name: wat-sync
description: "Thin portable skill wrapping the `wat-sync` CLI for Micélio Data Hub Conversation Sync: Windows producer onboarding/incremental updates (aliases, DPAPI credentials, OCR/STT, date-order & system-event hardening) and Hermes read-only delta consumption."
platforms: [windows, linux, macos]
metadata:
  hermes:
    tags: [whatsapp, data-hub, wat-sync, conversation-sync, read-only, incremental-sync]
---

# `wat-sync` — Shared Conversation Sync Skill

Thin wrapper around the installed `wat-sync` CLI. All parsing, reconciliation, authorization, DPAPI decryption, and verification logic lives inside `wat-sync` itself — do not reimplement it in shell scripts or prompts.

## Hard Guardrails

- **Secret hygiene:** Never print, log, echo, or pass bearer tokens, DPAPI blobs, decrypted credentials, or Cloudflare Access secrets on command lines or in chat/reports.
  - On Windows, store credentials once via `wat-sync auth store` (reads from environment variables or `--from-stdin-json` only).
  - On Linux/CI/Hermes, use protected environment variables (`MAS_DATA_HUB_URL`, `MAS_DATA_HUB_TOKEN`, optional paired `MAS_DATA_HUB_CF_ACCESS_CLIENT_ID` / `MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET`).
- **No raw binary uploads:** Never upload original `.zip` exports, `.opus`/`.mp3` audio, `.pdf`/`.jpg` documents, or raw `_chat.txt` files to the Data Hub or cloud agents. Only derived text, provenance, timings, and SHA-256 hashes leave the producer host.
- **Preserve original exports:** Never modify or delete source WhatsApp archives or folders. Use `--clean-media` only when temporary local staged copies (`<work-dir>\source\media` and `<work-dir>\stage`) should be purged **after** verified completion.
- **Explicit consumer acknowledgments only:** `wat-sync fetch` and `wat-sync update` always keep `acknowledged: false`.

---

## Windows Producer Mode (Antigravity / Local Workstation)

### Setup (one-time)

```powershell
pip install -e ".[producer]"          # OCR/PDF support
# Or with CUDA GPU STT:
pip install -e ".[producer,cuda]"

# Store MAS_DATA_HUB_* credentials encrypted under current Windows user DPAPI scope
wat-sync auth store
```

Persistent state defaults to `%LOCALAPPDATA%\wat-sync` (override with `WAT_SYNC_STATE_DIR` or `--state-dir`), storing `credentials.dpapi`, `aliases.json`, and per-conversation `conversations\<uuid>.json` (`date_order`).

### Common Workflows

```powershell
# List authorized conversations
wat-sync conversations list

# Provision a conversation idempotently and save its local alias
wat-sync conversations create --name "Synthetic Project"

# Preview onboarding/update locally (zero remote writes, zero deletions)
wat-sync update --name "Synthetic Project" --create `
  --source "C:\exports\chat.zip" --work-dir "C:\sync\run-01" --dry-run

# Full onboarding or incremental sync with local OCR + STT and post-success staged cleanup
wat-sync update --name "Synthetic Project" --create `
  --source "C:\exports\chat.zip" --work-dir "C:\sync\run-01" `
  --ocr --stt-model-dir "C:\models\whisper-large-v3" --clean-media

# Text-only sync (skips OCR/STT; cannot be combined with --ocr or --stt-model-dir)
wat-sync update --name "Synthetic Project" `
  --source "C:\exports\chat.zip" --work-dir "C:\sync\run-02" --text-only

# Ambiguous export (all dates have both fields <= 12): pass --date-order once
wat-sync update --name "Synthetic Project" `
  --source "C:\exports\chat.zip" --work-dir "C:\sync\run-03" --date-order dmy

# Resume an interrupted sync without losing request_key, saved options, or staged media
wat-sync update --name "Synthetic Project" --work-dir "C:\sync\run-01" --resume
```

- `--name` resolves from local `aliases.json` first, then unambiguously from authorized remote labels. Duplicate remote labels fail cleanly; pass `--conversation <UUID>` to disambiguate.
- Bounded WhatsApp system-event timestamp inversions (up to 30 minutes) are accommodated automatically with original ordinals and attachment SHA-256 hashes preserved, and reported under `reconciliation.system_event_normalizations`. Out-of-order user messages and contradictory dates still fail cleanly.

---

## Hermes Consumer Mode (Linux / VPS / Read-Only)

### Setup

```bash
pip install --no-deps -e .
```

Zero GPU, OCR, or server dependencies required. Configure `MAS_DATA_HUB_URL`, `MAS_DATA_HUB_TOKEN`, and optional paired `MAS_DATA_HUB_CF_ACCESS_CLIENT_ID` / `MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET` in the protected runtime environment.

### Read-Only Workflows

```bash
# List conversations granted to this consumer principal
wat-sync conversations list

# Check current head revision
wat-sync head --conversation "<UUID>" --json

# Fetch a verified revision delta (JSON + Markdown; keeps acknowledged: false)
wat-sync fetch --conversation "<UUID>" --base 0 \
  --json-out ./delta.json --markdown-out ./delta.md

# Stream a large revision range as independently verified pages
wat-sync fetch-pages --conversation "<UUID>" --base 0 --out-dir ./pages
```

Consumer principals are strictly read-only (`read` / consumer-bound `ack` only): they cannot create conversations or perform `import`, `enrich`, `cache`, or `resolve` operations. New conversations require an explicit operator/admin grant before a consumer can read them.
