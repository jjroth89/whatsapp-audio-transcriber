## MAS Data Hub — Conversation Sync (MAS-DH-01 candidate)

WAT is the local WhatsApp producer; Micélio Data Hub is the reusable managed PostgreSQL platform, and Conversation Sync its first domain interface. The existing standalone `whatsapp-transcribe` CLI remains supported. The deployed synthetic pilot at commit `9fa71b58594eb5109bb68f6f3f8e85877c8c1f82` passed Windows incremental sync, recovery and both consumer tests; new naming and installed `wat-sync` are under development, not yet active. No live business ingestion approved. Original media/documents/export archives never reach VPS/database, including logs/cache/encoded originals. Local processing only; no paid fallback.

Canonical [Data Hub architecture, API, onboarding, recovery and Hermes integration](https://github.com/jjroth89/micelio-ai-stack/tree/084759375c1b415ff23e6ca94f5804fd1be78b7f/docs/data-hub). Sprint [MAS #7](https://github.com/jjroth89/micelio-ai-stack/issues/7); producer [WAT #5](https://github.com/jjroth89/whatsapp-audio-transcriber/issues/5). Candidate client details will be updated to actual tested CLI syntax before deployment. Do not use standalone packaging to upload originals to Hermes or the Data Hub.

# WAT #5 — bounded Evidence API pilot

This branch is experimental and not the released CLI. The existing v1.4.0
standalone workflow remains unchanged. This pilot uses the actual WhatsApp parser,
local native STT/OCR backends, a PostgreSQL transaction journal, scoped FastAPI
and deterministic delta JSON/Markdown. No original attachment or archive upload
route exists. Only parsed text, extracted text, provenance, timing/page metadata
and hashes are persisted. Do not send encoded original files in text fields.

## Run the existing synthetic acceptance suite
The branch-only GitHub Actions integration uses a disposable PostgreSQL 16 DB,
actual HTTP client, native PDF extraction, and a synthetic cache fixture. It
fails on any skipped test. CI also runs a 5,100-operation mixed import/enrich/ack
benchmark with independent Ledger parity, native amd64/ARM64 container smoke,
restricted database roles, and a disposable pg_dump/pg_restore drill. No production DB or credentials are used. For local
tests use an explicitly disposable WAT_TEST_DSN (never the Coolify control DB),
Python 3.12, requirements-service.txt, httpx and pypdf. Set PYTHONPATH to src
and run python -m unittest discover -s experiments/reconciliation -v.

## Local Windows worker workflow (after authorized API is available)
Set PYTHONPATH=src and use the existing local WAT Python environment. The
Evidence API URL and scoped bearer token are provided through protected
WAT_EVIDENCE_URL / WAT_EVIDENCE_TOKEN environment variables, never CLI args.

1. python experiments/reconciliation/local_sync.py head --conversation UUID
2. python experiments/reconciliation/local_sync.py prepare --conversation UUID --base REV --chat PATH_TO_EXPORTED_CHAT_TXT --media-dir LOCAL_MEDIA_DIRECTORY --out pending.json
3. python experiments/reconciliation/local_sync.py submit --pending pending.json --receipt receipt.json
4. python experiments/reconciliation/local_extract.py --pending pending.json --media-dir LOCAL_MEDIA_DIRECTORY --stage-dir LOCAL_STAGE --stt-model-dir EXISTING_LOCAL_MODEL_SNAPSHOT --ocr
5. python experiments/reconciliation/local_sync.py fetch --conversation UUID --base CONSUMER_REV --target TARGET_REV --json-out delta.json --markdown-out delta.md

Step 4 replays the import safely, only processes accepted occurrences, checks
SHA-256 locally, obtains cache hits before inference and stages misses before
commit. STT uses the already installed local model directory (no download),
explicit cuda:float16 by default; OCR uses the existing optional OCR packages.
Use an explicit stable prompt file if needed; its digest is part of the cache
key. Failed/partial attempts are retained, never treated as successful cache
hits. An explicit retry tag is required to retry a confirmed nonsuccess attempt.
Videos and unsupported document formats remain metadata-only in this pilot.
Keep pending and staged proposals until their exact receipts are verified.
Generated deltas do not advance consumer acknowledgments automatically.
For larger ranges use local_sync.py fetch-pages --conversation UUID --base REV
--target TARGET --page-size 1000 --out-dir LOCAL_DIRECTORY. Each page has its
own SHA-256 and an immutable whole-range SHA-256; the local verifier streams
all events and deduplicated extraction records to validate that full hash.
The range-manifest.json appears only after complete verification. A consumer
ack must reference the full range hash, never a page hash. No automatic ack.

The read-only API exposes head, revision-range delta (JSON or Markdown), and
exact canonical message history with linked extraction evidence. Full-text
search and vector indexing are separate retrieval work; no full corpus needs
to be downloaded for a bounded delta or exact message lookup.

## Deployment candidate, not authorized production deployment
Dockerfile and compose.pilot.yml define a dedicated PostgreSQL volume and
non-root Evidence API, isolated internal network, no published DB/API port,
read-only API filesystem, no host keys or privileged runtime. Database
bootstrap creates the immutable evidence tables and a restricted NOLOGIN
wat_app role. An authorized operator must set the app login credential through
an approved protected channel and supply the restricted DSN, owner DB password,
and high-entropy scoped token hashes. Do not expose the DB. Do not reuse the
Coolify internal DB. Use approved private ingress and TLS only.

CI tests this Compose candidate on ephemeral native x86_64 and ARM64 runners.
Python and PostgreSQL base images are pinned by multi-architecture digest. Before any
Coolify provisioning: qualify exact ARM64 image digests/versions, current
capacity, backup/restore, role privileges and supported ChatGPT Desktop/Hermes
access; obtain explicit owner production authorization. No live data.

## Known bounds
This is a bounded pilot with materialized message/version, import key/link,
conflict, extraction link/request, consumer checkpoint and acknowledgment
tables alongside the append-only operation/event audit. The application role
has no DELETE or UPDATE on immutable audit/version tables. A conversation row
lock protects one atomic write; exact operation receipts are indexed. Imports
read overlapping timestamp windows plus a tail sentinel, enrich/resolve use
indexed identities, and ack streams the exact selected immutable range hash.
Full command history is not replayed on writes. The former 2,000-command and
64 MiB journal caps are removed; capacity still depends on actual host storage,
load and backup policy. Existing source observations remain immutable in the
journal, including overlapping exports; the API returns only requested deltas.
Request size is bounded (16 MiB), page content is bounded (24 MiB canonical
records, 1,000 events by default, max 20,000), and individual timestamp-minute
alignment retains its 1,000-observation bound. The pool defaults to 1–5
connections, with a 5s acquisition timeout, 3s lock timeout and 10s statement
timeout. Large full-range hashes still cost O(selected events and evidence).
Choose bounded revision ranges; use explicit pagination for large responses.
No automatic merge/revision of ambiguous identity or deletion by absence.
This fresh-schema pilot has no migration for any previously persisted pilot
database; no such live database is authorized or known to exist. Production
migration and recovery must be explicitly qualified. No original media bytes
are included in supported worker requests; intentionally encoding arbitrary
binary into a text field is outside this guarantee. Actual host ingress,
credential management, restore and consumer acceptance remain separate gates.

## Machine-to-machine ingress
For a dedicated Cloudflare Access Service Auth application, set the paired
WAT_CF_ACCESS_CLIENT_ID and WAT_CF_ACCESS_CLIENT_SECRET through the protected
client environment. Both CLI entrypoints use them alongside the independent
WAT bearer token. HTTPS required; redirects are refused. Never reuse management
credentials. Actual edge/origin authentication, TLS and receiver paths must be
verified before use.
