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
fails on any skipped test. No production DB or credentials are used. For local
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

CI tests this Compose candidate on an ephemeral x86_64 runner. Before any
Coolify provisioning: qualify exact ARM64 image digests/versions, current
capacity, backup/restore, role privileges and supported ChatGPT Desktop/Hermes
access; obtain explicit owner production authorization. No live data.

## Known bounds
This is a bounded pilot: PostgreSQL writes replay the immutable journal under
a conversation row lock, verify the event/extraction projection, and commit
atomically. Reads use indexed committed event/cache projections. Caps:
2,000 journal operations, 64 MiB aggregate command JSON, 100,000 history
events per conversation, 20,000 events per requested delta, 1,000 observations
per timestamp minute. Source export absence never deletes a message. Matching
is conservative, not proof of identity; ambiguities need explicit owner
resolution. Journal replay cost and repeated source text in import proposals
must be addressed before a large live corpus. No claims of general production
scale or proof against intentionally encoded binary data in arbitrary text.
