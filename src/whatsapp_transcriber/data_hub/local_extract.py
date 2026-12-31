"""Local extraction worker for already committed WAT observations.

Only derived text, timings, page metadata and hashes reach the Micélio Data Hub API.
The existing local Whisper and OCR backends are reused. Model downloads and
remote STT fallback are not part of this path. A staged attempt is retained
until its exact receipt has been verified; rerunning never loses pending work.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys
import threading
import time

from whatsapp_transcriber.data_hub.extraction_cache import ExtractionKey
from whatsapp_transcriber.data_hub.client import Client, sha256_file, write_once
from whatsapp_transcriber.data_hub.native_extraction import normalize_native, normalize_key
from whatsapp_transcriber.data_hub.postgres_journal import canonical, digest

OCR_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}

_FATAL_MESSAGE_MARKERS = (
    "cublas",
    "cudnn",
    "nvrtc",
    "cudart",
    "cuda error",
    "cuda out of memory",
    "out of memory",
    "no cuda-capable",
    "driver version is insufficient",
    "cannot be loaded",
    "is not found or cannot be loaded",
    "dll load failed",
    "failed to load",
    "shared library",
)


class FatalExtractionError(RuntimeError):
    """Unrecoverable environment/GPU error that must abort without poisoning receipts."""


def _is_fatal_extraction_error(exc: BaseException) -> bool:
    if isinstance(exc, (FatalExtractionError, MemoryError, ImportError, ModuleNotFoundError)):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _FATAL_MESSAGE_MARKERS)


def local_path(root, name):
    if (not name or name in (".", "..") or Path(name).name != name
            or "/" in name or "\\" in name or ":" in name):
        raise ValueError("unsafe attachment basename")
    path = root / name
    if path.is_symlink() or not path.is_file() or path.resolve().parent != root:
        return None
    return path


def model_fingerprint(directory):
    """Fingerprint the existing local model artifacts once per worker process."""
    root = Path(directory).resolve(strict=True)
    if not root.is_dir() or not (root / "model.bin").is_file() or not (root / "config.json").is_file():
        raise ValueError("explicit existing CTranslate2 model directory required")
    files = [(p.name, sha256_file(p)) for p in sorted(root.iterdir(), key=lambda x: x.name) if p.is_file()]
    return digest(files)


def _major_version_label(pkg_name: str) -> str:
    """Return a coarse major-version label (e.g. '1.x') so patch upgrades don't bust cache."""
    raw = version(pkg_name).strip()
    major = raw.split(".", 1)[0]
    return f"{major}.x" if major else "unknown"


class NativeProcessors:
    def __init__(self, *, model_dir=None, ocr=False, device="cuda", compute_type="float16",
                 batch_size=None, beam_size=5, language="pt", prompt="",
                 stt_workers=None, ocr_workers=None):
        self.model_dir = Path(model_dir).resolve(strict=True) if model_dir else None
        self.ocr = ocr
        self.device = device
        self.compute_type = compute_type
        self.batch_size = batch_size
        self.beam_size = beam_size
        self.language = language
        self.prompt = prompt
        self._requested_stt_workers = stt_workers
        self._requested_ocr_workers = ocr_workers
        self._stt_config = None
        self._stt_effective_batch = None
        self._stt_engine_version = None
        self._ocr_config = None
        self._ocr_engine_version = None
        self._transcriber = None
        self._ocr_engine = None
        self._stt_lock = threading.Lock()
        self._ocr_lock = threading.Lock()

    @property
    def stt_workers(self) -> int:
        if self.model_dir is None:
            return 1
        from whatsapp_transcriber.hardware import recommended_stt_workers
        profile, _, _ = self._stt()
        return recommended_stt_workers(profile, self._requested_stt_workers)

    @property
    def ocr_workers(self) -> int:
        if not self.ocr:
            return 1
        if self._requested_ocr_workers is not None:
            if type(self._requested_ocr_workers) is not int or self._requested_ocr_workers < 1:
                raise ValueError("ocr_workers must be a positive integer")
            return self._requested_ocr_workers
        return max(1, min(4, (os.cpu_count() or 2) // 2))

    def _stt(self):
        with self._stt_lock:
            if self._stt_config is None:
                from whatsapp_transcriber.hardware import detect_hardware, recommended_batch_size
                profile = detect_hardware(self.device, self.compute_type)
                fingerprint = model_fingerprint(self.model_dir)
                self._stt_effective_batch = recommended_batch_size(profile, self.batch_size)
                self._stt_engine_version = _major_version_label("faster-whisper")
                # Only semantic inference parameters belong in the cache key so
                # hardware/batch tuning, wat_version bumps, and package patch
                # upgrades do not invalidate previously verified transcripts.
                settings = {
                    "policy": "local_whisper_native_r2",
                    "beam_size": self.beam_size,
                    "language": self.language,
                    "prompt_sha256": sha256(self.prompt.encode("utf-8")).hexdigest(),
                    "vad_retry": True,
                    "word_timestamps": True,
                    "temperature": 0.0,
                }
                self._stt_config = (profile, fingerprint, settings)
            return self._stt_config

    def _ocr(self):
        with self._ocr_lock:
            if self._ocr_config is None:
                from whatsapp_transcriber.ocr import MAX_DOCUMENT_BYTES, MAX_PAGES, MAX_TEXT_CHARS, PDF_RENDER_SCALE
                self._ocr_engine_version = _major_version_label("rapidocr-onnxruntime")
                self._ocr_config = {
                    "policy": "native_pdf_rapidocr_r2",
                    "max_bytes": MAX_DOCUMENT_BYTES,
                    "max_pages": MAX_PAGES,
                    "max_aggregate_chars": MAX_TEXT_CHARS,
                    "render_scale": PDF_RENDER_SCALE,
                }
            return self._ocr_config

    def _ensure_transcriber(self):
        with self._stt_lock:
            if self._transcriber is None:
                from whatsapp_transcriber.backends.local_whisper import LocalWhisperTranscriber
                from whatsapp_transcriber.hardware import recommended_stt_workers, verify_cuda_runtime
                profile, _, _ = self._stt_config if self._stt_config is not None else self._stt()
                if profile.is_gpu:
                    verify_cuda_runtime()
                workers = recommended_stt_workers(profile, self._requested_stt_workers)
                os.environ["HF_HUB_OFFLINE"] = "1"
                os.environ["TRANSFORMERS_OFFLINE"] = "1"
                self._transcriber = LocalWhisperTranscriber(
                    model_name=str(self.model_dir),
                    device=profile.device,
                    compute_type=profile.compute_type,
                    batch_size=self._stt_effective_batch,
                    beam_size=self.beam_size,
                    num_workers=workers,
                )
            return self._transcriber

    def preflight(self, kinds):
        """Eagerly validate CUDA/DLLs and load shared model weights on the main thread before fan-out."""
        if "stt" in kinds and self.model_dir is not None:
            from whatsapp_transcriber.hardware import verify_cuda_runtime
            profile, _, _ = self._stt()
            if profile.is_gpu:
                verify_cuda_runtime()
            self._ensure_transcriber()
        if "ocr" in kinds and self.ocr:
            from whatsapp_transcriber.ocr import create_ocr_engine
            with self._ocr_lock:
                if self._ocr_engine is None:
                    self._ocr_engine = create_ocr_engine()

    def key_for(self, cid, row):
        suffix = Path(row["attachment_filename"]).suffix.lower()
        if row["attachment_type"] == "audio" and self.model_dir is not None:
            _, fingerprint, settings = self._stt()
            return asdict(ExtractionKey.make(
                cid, row["attachment_sha256"], "stt",
                "faster-whisper", self._stt_engine_version, fingerprint,
                self.language, settings,
            ))
        if self.ocr and suffix in OCR_EXTENSIONS and row["attachment_type"] in ("document", "image"):
            settings = {**self._ocr(), "format": suffix}
            return asdict(ExtractionKey.make(
                cid, row["attachment_sha256"], "ocr",
                "pypdf-rapidocr", self._ocr_engine_version,
                "bundled-default-models", "auto", settings,
            ))
        return None

    def compute(self, key, path):
        if key["kind"] == "stt":
            profile, fingerprint, _ = self._stt()
            transcriber = self._ensure_transcriber()
            raw = transcriber.transcribe(path, prompt=self.prompt or None, language=self.language)
            # The backend engine label contains its model argument; omit local paths.
            raw = {**raw, "engine": f"faster-whisper/{fingerprint} ({profile.device}:{profile.compute_type})"}
        else:
            from whatsapp_transcriber.ocr import create_ocr_engine, extract_media_text

            def lazy_engine(image):
                with self._ocr_lock:
                    if self._ocr_engine is None:
                        self._ocr_engine = create_ocr_engine()
                    engine = self._ocr_engine
                return engine(image)

            raw = extract_media_text(path, lazy_engine)
        return normalize_native(key["kind"], raw)


def process_pending(client, pending, media_dir, stage_dir, processors, retry_tag=None):
    """Replay the import for a verified receipt, then process accepted occurrences.

    An ambiguous/unaccepted observation is not processed or linked. Exact staged
    requests are resumed before re-running local inference. A new retry tag
    requires the preceding default attempt to have a confirmed nonsuccess receipt.

    Pipelining:
      - Cache lookups run concurrently (bounded pool).
      - Uncached STT jobs run on the GPU worker pool (`processors.stt_workers`)
        while OCR jobs run concurrently on CPU workers (`processors.ocr_workers`).
      - Fatal environment/CUDA/DLL errors abort immediately WITHOUT writing
        `.pending.json` or committing poisoned `failed` receipts.
      - Enrichments commit sequentially in deterministic ordinal order.
    """
    cid = pending["conversation_id"]
    root = Path(media_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("media directory required")
    stage = Path(stage_dir)
    stage.mkdir(parents=True, exist_ok=True)
    receipt = client.submit(pending)
    observations = pending["operation"]["observations"]
    counts = {
        "accepted": len(receipt["accepted"]),
        "conflicts": len(receipt["conflict_ids"]),
        "computed": 0,
        "cache_hits": 0,
        "resumed": 0,
        "linked_receipts": 0,
        "success": 0,
        "partial": 0,
        "failed": 0,
        "skipped": 0,
    }

    if retry_tag:
        if not isinstance(retry_tag, str) or not retry_tag.strip() or len(retry_tag) > 64:
            raise ValueError("invalid retry tag")

    # Phase 1: Classify accepted occurrences (resumed vs cache-lookup).
    items = []
    need_cache = []
    for ordinal, mid, msg_revision in receipt["accepted"]:
        row = observations[ordinal - 1]
        if not row["attachment_filename"] or not row["attachment_sha256"]:
            continue
        k = processors.key_for(cid, row)
        if k is None:
            counts["skipped"] += 1
            continue
        k = normalize_key(k)
        stem = digest({"message_id": mid, "message_revision": msg_revision, "key": k})
        if retry_tag:
            default_receipt = stage / (stem + ".receipt.json")
            if not default_receipt.is_file():
                counts["skipped"] += 1
                continue
            if json.loads(default_receipt.read_text(encoding="utf-8"))["status"] == "success":
                counts["skipped"] += 1
                continue
            stem = digest({"attempt": stem, "retry": retry_tag})
        request_path = stage / (stem + ".pending.json")
        receipt_path = stage / (stem + ".receipt.json")
        expected = {"message_id": mid, "message_revision": msg_revision, "extraction_key": k}
        entry = {
            "ordinal": ordinal,
            "row": row,
            "key": k,
            "stem": stem,
            "request_path": request_path,
            "receipt_path": receipt_path,
            "expected": expected,
            "op": None,
            "status_source": None,
        }
        if request_path.is_file():
            op = json.loads(request_path.read_text(encoding="utf-8"))
            if any(op.get(n) != v for n, v in expected.items()):
                raise ValueError("staged attempt identity mismatch")
            if op.get("request_key") != digest({"stage": stem, "result": op.get("result"), "attempt_id": op.get("attempt_id")}):
                raise ValueError("staged request key mismatch")
            entry["op"] = op
            entry["status_source"] = "resumed"
        else:
            need_cache.append(entry)
        items.append(entry)

    # Phase 2: Bounded concurrent cache lookups for non-resumed items (deduplicated by key_sha256).
    to_compute_stt = []
    to_compute_ocr = []
    leader_by_key_sha = {}
    if need_cache:
        unique_keys = {}
        for entry in need_cache:
            ksha = digest(entry["key"])
            entry["key_sha256"] = ksha
            if ksha not in unique_keys:
                unique_keys[ksha] = entry["key"]

        cache_workers = min(4, len(unique_keys))
        cache_results = {}
        if cache_workers == 1:
            ksha, kobj = next(iter(unique_keys.items()))
            cache_results[ksha] = client.cache(cid, kobj)
        else:
            with ThreadPoolExecutor(max_workers=cache_workers) as pool:
                future_map = {pool.submit(client.cache, cid, kobj): ksha for ksha, kobj in unique_keys.items()}
                for fut in as_completed(future_map):
                    cache_results[future_map[fut]] = fut.result()

        for entry in need_cache:
            ksha = entry["key_sha256"]
            cached = cache_results[ksha]
            if cached:
                op = {**entry["expected"], "result": None, "attempt_id": cached["attempt_id"]}
                op["request_key"] = digest({"stage": entry["stem"], "result": op["result"], "attempt_id": op["attempt_id"]})
                op["base"] = 0
                entry["op"] = op
                entry["status_source"] = "cache_hit"
            else:
                path = local_path(root, entry["row"]["attachment_filename"])
                if path is None or sha256_file(path) != entry["row"]["attachment_sha256"]:
                    counts["skipped"] += 1
                    continue
                entry["path"] = path
                if ksha in leader_by_key_sha:
                    # Deduplicate identical uncached content within the same batch.
                    entry["duplicate_of"] = leader_by_key_sha[ksha]
                else:
                    leader_by_key_sha[ksha] = entry
                    if entry["key"]["kind"] == "stt":
                        to_compute_stt.append(entry)
                    else:
                        to_compute_ocr.append(entry)

    # Phase 3: Preflight (fail fast on missing DLLs / CUDA errors before launching workers).
    kinds_needed = set()
    if to_compute_stt:
        kinds_needed.add("stt")
    if to_compute_ocr:
        kinds_needed.add("ocr")
    if kinds_needed:
        preflight_fn = getattr(processors, "preflight", None)
        if callable(preflight_fn):
            preflight_fn(kinds_needed)

    # Phase 4: Execute uncached STT (GPU pool) and OCR (CPU pool) concurrently.
    write_lock = threading.Lock()
    progress_counts = {"stt": 0, "ocr": 0}
    totals = {"stt": len(to_compute_stt), "ocr": len(to_compute_ocr)}

    def _run_item(entry):
        kind = entry["key"]["kind"]
        t0 = time.monotonic()
        try:
            result = processors.compute(entry["key"], entry["path"])
        except Exception as exc:
            if _is_fatal_extraction_error(exc):
                raise
            result = normalize_native(kind, {"error": type(exc).__name__})
        elapsed = time.monotonic() - t0
        # Do not commit a result if the original changed during inference.
        if sha256_file(entry["path"]) != entry["row"]["attachment_sha256"]:
            raise ValueError("attachment changed during extraction")
        op = {**entry["expected"], "result": result, "attempt_id": None}
        op["request_key"] = digest({"stage": entry["stem"], "result": op["result"], "attempt_id": op["attempt_id"]})
        with write_lock:
            progress_counts[kind] += 1
            done = progress_counts[kind]
            tag = kind.upper()
            print(f"[{tag} {done}/{totals[kind]}] {elapsed:.1f}s ({result['status']})", file=sys.stderr, flush=True)
        return entry, op

    if to_compute_stt or to_compute_ocr:
        stt_max = max(1, min(len(to_compute_stt), int(getattr(processors, "stt_workers", 1)))) if to_compute_stt else 0
        ocr_max = max(1, min(len(to_compute_ocr), int(getattr(processors, "ocr_workers", 1)))) if to_compute_ocr else 0
        futures = []
        fatal_error = None
        pools = []
        try:
            if stt_max:
                stt_pool = ThreadPoolExecutor(max_workers=stt_max, thread_name_prefix="wat-stt")
                pools.append(stt_pool)
                for entry in to_compute_stt:
                    futures.append(stt_pool.submit(_run_item, entry))
            if ocr_max:
                ocr_pool = ThreadPoolExecutor(max_workers=ocr_max, thread_name_prefix="wat-ocr")
                pools.append(ocr_pool)
                for entry in to_compute_ocr:
                    futures.append(ocr_pool.submit(_run_item, entry))

            for fut in as_completed(futures):
                try:
                    entry, op = fut.result()
                except Exception as exc:
                    fatal_error = exc
                    for pending_fut in futures:
                        pending_fut.cancel()
                    break
                entry["op"] = op
                entry["status_source"] = "computed"
        finally:
            for pool in pools:
                pool.shutdown(wait=(fatal_error is None), cancel_futures=(fatal_error is not None))

        if fatal_error is not None:
            raise fatal_error

    # Phase 5: Persist pending ops and commit enrichments sequentially in deterministic ordinal order.
    committed_success_attempts = {}
    for entry in items:
        if "duplicate_of" in entry and entry["op"] is None:
            leader = entry["duplicate_of"]
            ksha = entry["key_sha256"]
            if ksha in committed_success_attempts:
                op = {**entry["expected"], "result": None, "attempt_id": committed_success_attempts[ksha]}
                op["request_key"] = digest({"stage": entry["stem"], "result": op["result"], "attempt_id": op["attempt_id"]})
                entry["op"] = op
                entry["status_source"] = "cache_hit"
            elif leader.get("op") is not None:
                op = {**entry["expected"], "result": leader["op"]["result"], "attempt_id": None}
                op["request_key"] = digest({"stage": entry["stem"], "result": op["result"], "attempt_id": op["attempt_id"]})
                entry["op"] = op
                entry["status_source"] = "computed"
        if entry["op"] is None:
            continue
        source = entry["status_source"]
        op = entry["op"]
        if source == "resumed":
            counts["resumed"] += 1
        else:
            if source == "cache_hit":
                counts["cache_hits"] += 1
            elif source == "computed":
                counts["computed"] += 1
            op = {**op, "base": client.head(cid)}
            write_once(entry["request_path"], canonical(op))
            entry["op"] = op
        committed = client.enrich(cid, {**op, "base": client.head(cid)})
        write_once(entry["receipt_path"], canonical(committed))
        if committed["status"] == "success":
            committed_success_attempts[digest(entry["key"])] = committed["attempt_id"]
        counts[committed["status"]] += 1
        counts["linked_receipts"] += int(committed["linked"])

    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pending", type=Path, required=True)
    parser.add_argument("--media-dir", type=Path, required=True)
    parser.add_argument("--stage-dir", type=Path, required=True)
    parser.add_argument("--stt-model-dir", type=Path)
    parser.add_argument("--ocr", action="store_true")
    parser.add_argument("--device", choices=("cuda", "cpu", "auto"), default="cuda")
    parser.add_argument("--compute-type", default="float16")
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--stt-workers", type=int, default=None)
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--language", default="pt")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--retry-tag")
    args = parser.parse_args()
    if not args.stt_model_dir and not args.ocr:
        parser.error("select --stt-model-dir and/or --ocr")
    try:
        pending = json.loads(args.pending.read_text(encoding="utf-8"))
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else ""
        processors = NativeProcessors(
            model_dir=args.stt_model_dir,
            ocr=args.ocr,
            device=args.device,
            compute_type=args.compute_type,
            batch_size=args.batch_size,
            beam_size=args.beam_size,
            language=args.language,
            prompt=prompt,
            stt_workers=args.stt_workers,
        )
        client = Client.from_env()
        print(canonical(process_pending(client, pending, args.media_dir, args.stage_dir, processors, args.retry_tag)))
    except Exception as exc:
        if _is_fatal_extraction_error(exc):
            parser.exit(1, f"Extraction worker failed: {type(exc).__name__}: {exc}\n")
        parser.exit(1, f"Extraction worker failed: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
