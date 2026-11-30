"""Local extraction worker for already committed WAT observations.

Only derived text, timings, page metadata and hashes reach the Micélio Data Hub API.
The existing local Whisper and OCR backends are reused. Model downloads and
remote STT fallback are not part of this path. A staged attempt is retained
until its exact receipt has been verified; rerunning never loses pending work.
"""
import argparse
from dataclasses import asdict
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path

from whatsapp_transcriber.data_hub.extraction_cache import ExtractionKey
from whatsapp_transcriber.data_hub.client import Client, sha256_file, write_once
from whatsapp_transcriber.data_hub.native_extraction import normalize_native, normalize_key
from whatsapp_transcriber.data_hub.postgres_journal import canonical, digest

OCR_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}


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


class NativeProcessors:
    def __init__(self, *, model_dir=None, ocr=False, device="cuda", compute_type="float16",
                 batch_size=8, beam_size=5, language="pt", prompt=""):
        self.model_dir = Path(model_dir).resolve(strict=True) if model_dir else None
        self.ocr = ocr
        self.device = device
        self.compute_type = compute_type
        self.batch_size = batch_size
        self.beam_size = beam_size
        self.language = language
        self.prompt = prompt
        self._stt_config = None
        self._ocr_config = None
        self._transcriber = None
        self._ocr_engine = None

    def _stt(self):
        if self._stt_config is None:
            from whatsapp_transcriber.hardware import detect_hardware
            from whatsapp_transcriber import __version__
            profile = detect_hardware(self.device, self.compute_type)
            fingerprint = model_fingerprint(self.model_dir)
            effective_batch = self.batch_size if profile.is_gpu else max(1, min(4, self.batch_size))
            settings = {"wat_version": __version__, "policy": "local_whisper_native_r1",
                "packages": {p: version(p) for p in ("faster-whisper","ctranslate2","av","tokenizers")},
                "device": profile.device, "compute_type": profile.compute_type,
                "batch_size": effective_batch, "beam_size": self.beam_size,
                "language": self.language, "prompt_sha256": sha256(self.prompt.encode("utf-8")).hexdigest(),
                "vad_retry": True, "word_timestamps": True, "temperature": 0.0}
            self._stt_config = (profile, fingerprint, settings)
        return self._stt_config

    def _ocr(self):
        if self._ocr_config is None:
            from whatsapp_transcriber import __version__
            from whatsapp_transcriber.ocr import MAX_DOCUMENT_BYTES, MAX_PAGES, MAX_TEXT_CHARS, PDF_RENDER_SCALE
            self._ocr_config = {"wat_version": __version__, "policy": "native_pdf_rapidocr_r1",
                "packages": {p: version(p) for p in ("pypdf","pypdfium2","rapidocr-onnxruntime","onnxruntime","numpy","Pillow")},
                "max_bytes": MAX_DOCUMENT_BYTES, "max_pages": MAX_PAGES,
                "max_aggregate_chars": MAX_TEXT_CHARS, "render_scale": PDF_RENDER_SCALE}
        return self._ocr_config

    def key_for(self, cid, row):
        suffix = Path(row["attachment_filename"]).suffix.lower()
        if row["attachment_type"] == "audio" and self.model_dir is not None:
            _, fingerprint, settings = self._stt()
            return asdict(ExtractionKey.make(cid, row["attachment_sha256"], "stt",
                "faster-whisper", settings["packages"]["faster-whisper"], fingerprint,
                self.language, settings))
        if self.ocr and suffix in OCR_EXTENSIONS and row["attachment_type"] in ("document", "image"):
            settings = {**self._ocr(), "format": suffix}
            return asdict(ExtractionKey.make(cid, row["attachment_sha256"], "ocr",
                "pypdf-rapidocr", settings["packages"]["rapidocr-onnxruntime"],
                "bundled-default-models", "auto", settings))
        return None

    def compute(self, key, path):
        if key["kind"] == "stt":
            from whatsapp_transcriber.backends.local_whisper import LocalWhisperTranscriber
            profile, fingerprint, settings = self._stt()
            if self._transcriber is None:
                os.environ["HF_HUB_OFFLINE"] = "1"
                os.environ["TRANSFORMERS_OFFLINE"] = "1"
                self._transcriber = LocalWhisperTranscriber(
                    model_name=str(self.model_dir), device=profile.device,
                    compute_type=profile.compute_type, batch_size=settings["batch_size"],
                    beam_size=self.beam_size)
            raw = self._transcriber.transcribe(path, prompt=self.prompt or None, language=self.language)
            # The backend engine label contains its model argument; omit local paths.
            raw = {**raw, "engine": f"faster-whisper/{fingerprint} ({profile.device}:{profile.compute_type})"}
        else:
            from whatsapp_transcriber.ocr import create_ocr_engine, extract_media_text
            def lazy_engine(image):
                if self._ocr_engine is None:
                    self._ocr_engine = create_ocr_engine()
                return self._ocr_engine(image)
            raw = extract_media_text(path, lazy_engine)
        return normalize_native(key["kind"], raw)


def process_pending(client, pending, media_dir, stage_dir, processors, retry_tag=None):
    """Replay the import for a verified receipt, then process accepted occurrences.

    An ambiguous/unaccepted observation is not processed or linked. Exact staged
    requests are resumed before re-running local inference. A new retry tag
    requires the preceding default attempt to have a confirmed nonsuccess receipt.
    """
    cid = pending["conversation_id"]
    root = Path(media_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("media directory required")
    stage = Path(stage_dir)
    stage.mkdir(parents=True, exist_ok=True)
    receipt = client.submit(pending)
    observations = pending["operation"]["observations"]
    counts = {"accepted": len(receipt["accepted"]), "conflicts": len(receipt["conflict_ids"]),
              "computed": 0, "cache_hits": 0, "resumed": 0, "linked_receipts": 0,
              "success": 0, "partial": 0, "failed": 0, "skipped": 0}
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
            if not isinstance(retry_tag, str) or not retry_tag.strip() or len(retry_tag) > 64:
                raise ValueError("invalid retry tag")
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
        if request_path.is_file():
            op = json.loads(request_path.read_text(encoding="utf-8"))
            if any(op.get(n) != v for n,v in expected.items()):
                raise ValueError("staged attempt identity mismatch")
            if op.get("request_key") != digest({"stage":stem,"result":op.get("result"),"attempt_id":op.get("attempt_id")}):
                raise ValueError("staged request key mismatch")
            counts["resumed"] += 1
        else:
            cached = client.cache(cid, k)
            if cached:
                op = {**expected, "result": None, "attempt_id": cached["attempt_id"]}
                counts["cache_hits"] += 1
            else:
                path = local_path(root, row["attachment_filename"])
                if path is None or sha256_file(path) != row["attachment_sha256"]:
                    counts["skipped"] += 1
                    continue
                try:
                    result = processors.compute(k, path)
                except Exception as exc:
                    result = normalize_native(k["kind"], {"error": type(exc).__name__})
                # Do not commit a result if the original changed during inference.
                if sha256_file(path) != row["attachment_sha256"]:
                    raise ValueError("attachment changed during extraction")
                op = {**expected, "result": result, "attempt_id": None}
                counts["computed"] += 1
            op["request_key"] = digest({"stage":stem,"result":op["result"],"attempt_id":op["attempt_id"]})
            op["base"] = client.head(cid)
            write_once(request_path, canonical(op))
        # Safe retry: base may advance, but request identity and source revision
        # remain pinned. Server rejects a changed source or reused key.
        committed = client.enrich(cid, {**op, "base": client.head(cid)})
        write_once(receipt_path, canonical(committed))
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
    parser.add_argument("--device", choices=("cuda","cpu","auto"), default="cuda")
    parser.add_argument("--compute-type", default="float16")
    parser.add_argument("--batch-size", type=int, default=8)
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
        processors = NativeProcessors(model_dir=args.stt_model_dir, ocr=args.ocr,
            device=args.device, compute_type=args.compute_type, batch_size=args.batch_size,
            beam_size=args.beam_size, language=args.language, prompt=prompt)
        client = Client.from_env()
        print(canonical(process_pending(client, pending, args.media_dir, args.stage_dir, processors, args.retry_tag)))
    except Exception as exc:
        parser.exit(1, f"Extraction worker failed: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
