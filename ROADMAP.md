## MAS Data Hub — Conversation Sync (MAS-DH-01 candidate)

WAT is the local WhatsApp producer (`wat-sync`); Micélio Data Hub is the reusable managed PostgreSQL platform, and Conversation Sync its first domain interface. The existing standalone `whatsapp-transcribe` CLI remains supported. The deployed synthetic pilot at commit `9fa71b58594eb5109bb68f6f3f8e85877c8c1f82` passed Windows incremental sync, recovery and both consumer tests; candidate `wat-sync` package modules (`src/whatsapp_transcriber/data_hub/`), `deploy/data-hub/` Compose/migration assets, and `.github/workflows/data-hub-integration.yml` await exact-head CI and operator cutover. No live business ingestion approved. Original media, documents, and export archives never reach VPS or database, including logs, cache, or encoded originals. Local processing only; no paid fallback.

Canonical [Data Hub architecture, API, onboarding, recovery and Hermes integration](https://github.com/jjroth89/micelio-ai-stack/tree/084759375c1b415ff23e6ca94f5804fd1be78b7f/docs/data-hub); quickstart [deploy/data-hub/README.md](deploy/data-hub/README.md); thin shared agent skill [skills/wat-sync/SKILL.md](skills/wat-sync/SKILL.md). Sprint [MAS #7](https://github.com/jjroth89/micelio-ai-stack/issues/7); producer [WAT #5](https://github.com/jjroth89/whatsapp-audio-transcriber/issues/5); hardening & self-service onboarding [WAT #9](https://github.com/jjroth89/whatsapp-audio-transcriber/issues/9) (Phases 1–4 implemented on `feature/mas-data-hub`: parser date-order & bounded system-event hardening, DB-backed auth & dynamic provisioning, persistent Windows CLI with native DPAPI loader/aliases/`--text-only`/`--clean-media`/`--dry-run`, shared skill & E2E synthetic acceptance). Do not use standalone packaging to upload originals to Hermes or the Data Hub.

> **Public self-hosting roadmap:** Adjacent Data Hub connections, private `micelio-ai-stack` doc references, and Coolify/Cloudflare Access assumptions are currently specific to the maintainer's reference infrastructure. Decoupling the Data Hub for turnkey public self-hosting is tracked for a future release in [WAT #7](https://github.com/jjroth89/whatsapp-audio-transcriber/issues/7).

# Roadmap & Backlog — `whatsapp-audio-transcriber`

This document tracks planned bug fixes, determinism improvements, and feature enhancements for upcoming releases.

---

## `v1.2.1` — Deterministic Corpus Hardening (implemented on feature branch) (`bug` / `enhancement`)

Target: eliminate downstream AI agent "missing media / incomplete verification" disclaimers when ingesting `*_agent_pack.zip`.

- [x] **Fix false-positive attachment matching (`parser.py`):**
  - Only classify a line as a file attachment if it carries an explicit WhatsApp attachment marker (`(file attached)`, `(arquivo anexado)`, `<attached: ...>`) or matches a real filename present in the source archive/directory.
  - Prevent plain-text mentions (e.g., `"send as .pdf"`, `"contract.docx"`) from being tagged as `missing_from_export`.
- [x] **Exclude raw `.txt` export from `*_agent_pack.zip` (`cli.py`):**
  - Keep `enriched_chat.md` and `enriched_chat.json` as the sole canonical conversation sources inside `--rezip` bundles so downstream agents do not cross-check raw `.opus` lines against `media/`.
- [x] **Reframe retention manifest as a Complete Text Corpus (`formatter.py`):**
  - Replace alarmist status wording (`purged`, `excluded`, `missing`) with positive, unambiguous corpus framing (`complete_text_corpus`, `text_equivalent_verified`, `decorative_stickers_skipped`).
  - Add an explicit ingestion contract header instructing downstream LLMs not to flag transcribed A/V streams or skipped stickers as missing data.
- [x] **Add Top-of-File Corpus Index (`formatter.py`):**
  - Generate a compact inventory table at the top of `enriched_chat.md` listing all retained PDFs, CAD drawings, `.vcf` contacts, and images with their timestamps and relative links.

---

## `v1.3.0` — Local Deterministic Document & Photo Text Extraction (`enhancement`, implemented on feature branch)

Target: pre-extract text from PDFs and images locally before cloud LLM ingestion, minimizing reliance on downstream agent OCR/reading.

- [x] **Native PDF Text Extraction (`pymupdf` / `fitz`):**
  - Extract embedded text deterministically from PDF attachments in `media/`.
  - Store extracted text in `enriched_chat.json` (and reference/inline cleanly in `enriched_chat.md`).
  - Automatically detect scanned/image-only PDFs (0 extracted characters) and route them to OCR.
- [x] **Local Photo & Scanned-PDF OCR (`rapidocr-onnxruntime` via optional `[ocr]` extra / `--ocr` flag):**
  - Pure-`pip` ONNX OCR with zero external binary installers required on Windows/Linux/macOS.
  - Extract text from `.jpg`/`.png` photos (receipts, bank slips, screenshots, handwritten/printed notes) and scanned PDF pages.
  - Inline `> [OCR]: "..."` under `[IMAGE]` / `[DOCUMENT]` entries; cleanly tag text-free visual photos.

### v1.2.1 verification note

Synthetic coverage includes filename-prose false positives, explicit missing references, duplicate flattened basenames, agent ZIP allowlisting with legitimate text documents, folder-source preservation, stale-output rejection and truthful schema-v2 coverage. Local runner acceptance is tracked separately; unchecked v1.3.0 items remain pending.

### v1.3.0 verification note

The optional `[ocr]` extra uses pypdf + pypdfium2 (permissive-license route) and rapidocr-onnxruntime 1.4.x. Synthetic tests exercise native PDF, blank/scanned fallback, image success/no-text/failure and `--media none --ocr` packaging. Local runner verification is recorded separately; these checkboxes describe source implementation, not a claim of passing platform tests.
