"""Installable CLI entrypoint (`wat-sync`) for Micélio Data Hub Conversation Sync.

Preserves low-level operations (`head`, `prepare`, `submit`, `fetch`,
`fetch-pages`, `extract`) and provides the safe local `update` workflow for
WhatsApp ZIP archives and directories. Originals never leave the local host,
no automatic consumer acknowledgments are sent, and no credentials or raw payloads
are printed in error messages.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from whatsapp_transcriber.data_hub.archive_extract import stage_local_source
from whatsapp_transcriber.data_hub.client import Client, prepare, write_once
from whatsapp_transcriber.data_hub.delta_artifact import render_markdown
from whatsapp_transcriber.data_hub.local_extract import NativeProcessors, process_pending
from whatsapp_transcriber.data_hub.postgres_journal import MAX_BODY, canonical


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _add_extract_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--stt-model-dir", type=Path)
    parser.add_argument("--ocr", action="store_true")
    parser.add_argument("--device", choices=("cuda", "cpu", "auto"), default="cuda")
    parser.add_argument("--compute-type", default="float16")
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--language", default="pt")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--retry-tag")


def run_update(
    args: argparse.Namespace,
    *,
    client_factory=None,
    processors_factory=None,
) -> dict:
    """Run fresh or resumed local ZIP/folder sync update without automatic ack."""
    if client_factory is None:
        client_factory = Client.from_env
    if processors_factory is None:
        processors_factory = NativeProcessors
    cid = str(UUID(args.conversation))
    work_dir = Path(args.work_dir)
    state_path = work_dir / "sync-state.json"
    pending_path = work_dir / "pending-import.json"
    receipt_path = work_dir / "commit-receipt.json"
    source_dir = work_dir / "source"
    stage_dir = work_dir / "stage"
    delta_dir = work_dir / "delta"

    if not args.resume:
        if args.source is None:
            raise ValueError("--source is required for a fresh update")
        existing = [
            p.name
            for p in (state_path, pending_path, receipt_path, source_dir, delta_dir)
            if p.exists()
        ]
        if existing:
            raise ValueError(
                "work directory already contains sync state; pass --resume or use a fresh directory"
            )
        work_dir.mkdir(parents=True, exist_ok=True)
        staged = stage_local_source(args.source, source_dir)
        client = client_factory()
        head_before = client.head(cid)
        if args.base is not None and args.base != head_before:
            raise ValueError("explicit --base does not match remote head")
        pending = prepare(cid, head_before, staged.chat_path, staged.media_dir)
        write_once(pending_path, canonical(pending))
        state = {
            "conversation_id": cid,
            "status": "prepared",
            "base": head_before,
            "head_before": head_before,
            "request_key": pending["operation"]["request_key"],
            "source_sha256": pending["operation"]["source_sha256"],
            "chat_filename": staged.chat_path.name,
            "media_file_count": max(0, staged.file_count - 1),
            "target_revision": None,
            "acknowledged": False,
        }
        _write_atomic(state_path, canonical(state))
        staged_media_dir = staged.media_dir
    else:
        if not state_path.is_file() or not pending_path.is_file() or not source_dir.is_dir():
            raise ValueError("work directory lacks complete resumable sync state")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        if state.get("conversation_id") != cid or pending.get("conversation_id") != cid:
            raise ValueError("work directory conversation does not match --conversation")
        op = pending.get("operation") or {}
        if op.get("request_key") != state.get("request_key"):
            raise ValueError("pending proposal identity mismatches sync state")
        if args.base is not None and args.base != op.get("base"):
            raise ValueError("explicit --base does not match pending proposal")
        chat_name = state.get("chat_filename")
        staged_chat = source_dir / str(chat_name)
        if not chat_name or not staged_chat.is_file():
            raise ValueError("staged chat export missing in work directory")
        staged_hash = sha256(staged_chat.read_bytes()).hexdigest()
        if staged_hash != op.get("source_sha256"):
            raise ValueError("staged chat checksum mismatches pending proposal")
        if args.source is not None:
            with tempfile.TemporaryDirectory(prefix="wat-sync-verify-") as tmp:
                check = stage_local_source(args.source, Path(tmp) / "src")
                if sha256(check.chat_path.read_bytes()).hexdigest() != op.get("source_sha256"):
                    raise ValueError(
                        "supplied --source differs from pending sync state; refusing overwrite"
                    )
        client = client_factory()
        head_before = state["head_before"]
        staged_media_dir = source_dir / "media"

    receipt = client.submit(pending)
    write_once(receipt_path, canonical(receipt))

    extraction_counts = None
    if args.stt_model_dir or args.ocr:
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else ""
        processors = processors_factory(
            model_dir=args.stt_model_dir,
            ocr=args.ocr,
            device=args.device,
            compute_type=args.compute_type,
            batch_size=args.batch_size,
            beam_size=args.beam_size,
            language=args.language,
            prompt=prompt,
        )
        extraction_counts = process_pending(
            client, pending, staged_media_dir, stage_dir, processors, args.retry_tag
        )

    current_revision = client.head(cid)
    delta_base = args.delta_base if args.delta_base is not None else head_before
    delta_info = None
    if not args.skip_delta and (current_revision > delta_base or args.delta_base is not None):
        delta_dir.mkdir(parents=True, exist_ok=True)
        try:
            delta = client.delta(cid, delta_base, current_revision)
            json_path = delta_dir / "delta.json"
            md_path = delta_dir / "delta.md"
            write_once(json_path, canonical(delta))
            write_once(md_path, render_markdown(delta))
            delta_info = {
                "mode": "single",
                "base": delta_base,
                "target": current_revision,
                "sha256": delta["sha256"],
                "json_path": str(json_path),
                "markdown_path": str(md_path),
            }
        except RuntimeError:
            manifest = client.fetch_pages(
                cid, delta_base, current_revision, delta_dir, limit=args.page_size
            )
            delta_info = {
                "mode": "paginated",
                **manifest,
                "manifest_path": str(delta_dir / "range-manifest.json"),
            }

    state = {
        **state,
        "status": "completed",
        "target_revision": receipt["target"],
        "current_revision": current_revision,
        "import_id": receipt["import_id"],
        "acknowledged": False,
    }
    _write_atomic(state_path, canonical(state))

    return {
        "conversation_id": cid,
        "status": "completed",
        "head_before": head_before,
        "current_revision": current_revision,
        "import_id": receipt["import_id"],
        "new_count": len(receipt["new_ids"]),
        "match_count": len(receipt["matches"]),
        "conflict_count": len(receipt["conflict_ids"]),
        "pending_path": str(pending_path),
        "receipt_path": str(receipt_path),
        "extraction": extraction_counts,
        "delta": delta_info,
        "acknowledged": False,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wat-sync",
        description=(
            "Local-only WAT producer CLI for Micélio Data Hub Conversation Sync. "
            "Originals never leave the local host."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("head", help="Fetch current conversation head revision.")
    p.add_argument("--conversation", required=True)
    p.add_argument("--json", action="store_true", dest="as_json")

    p = sub.add_parser("prepare", help="Prepare a local text/hash import proposal.")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--chat", type=Path, required=True)
    p.add_argument("--media-dir", type=Path)
    p.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("submit", help="Submit a prepared pending proposal.")
    p.add_argument("--pending", type=Path, required=True)
    p.add_argument("--receipt", type=Path, required=True)

    p = sub.add_parser("fetch", help="Fetch and verify a revision delta JSON + Markdown.")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--target", type=int)
    p.add_argument("--json-out", type=Path, required=True)
    p.add_argument("--markdown-out", type=Path, required=True)

    p = sub.add_parser("fetch-pages", help="Stream and verify a paginated revision range.")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--target", type=int)
    p.add_argument("--page-size", type=int, default=1000)
    p.add_argument("--out-dir", type=Path, required=True)

    p = sub.add_parser("extract", help="Run local STT/OCR enrichment for committed observations.")
    p.add_argument("--pending", type=Path, required=True)
    p.add_argument("--media-dir", type=Path, required=True)
    p.add_argument("--stage-dir", type=Path, required=True)
    _add_extract_flags(p)

    p = sub.add_parser(
        "update",
        help="Safely stage a local WhatsApp ZIP or directory, submit, optionally extract, and fetch verified delta.",
    )
    p.add_argument("--conversation", required=True)
    p.add_argument("--source", type=Path)
    p.add_argument("--work-dir", type=Path, required=True)
    p.add_argument("--base", type=int)
    p.add_argument("--delta-base", type=int)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--page-size", type=int, default=1000)
    p.add_argument("--skip-delta", action="store_true")
    _add_extract_flags(p)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            pending = prepare(args.conversation, args.base, args.chat, args.media_dir)
            write_once(args.out, canonical(pending))
            print("Prepared text-only proposal; not committed.")
            return

        if args.command == "extract" and not args.stt_model_dir and not args.ocr:
            parser.error("select --stt-model-dir and/or --ocr")

        if args.command == "update":
            summary = run_update(args)
            print(canonical(summary))
            return

        client = Client.from_env()
        if args.command == "submit":
            if args.pending.stat().st_size > MAX_BODY:
                raise ValueError("pending proposal exceeds bound")
            result = client.submit(json.loads(args.pending.read_text(encoding="utf-8")))
            write_once(args.receipt, canonical(result))
            print("Commit receipt verified; pending proposal retained.")
        elif args.command == "head":
            rev = client.head(args.conversation)
            if args.as_json:
                print(canonical({"conversation_id": str(UUID(args.conversation)), "revision": rev}))
            else:
                print(rev)
        elif args.command == "fetch-pages":
            print(
                canonical(
                    client.fetch_pages(
                        args.conversation, args.base, args.target, args.out_dir, args.page_size
                    )
                )
            )
        elif args.command == "fetch":
            result = client.delta(args.conversation, args.base, args.target)
            write_once(args.json_out, canonical(result))
            write_once(args.markdown_out, render_markdown(result))
            print("Delta verified and rendered; no consumer acknowledgment sent.")
        elif args.command == "extract":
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
            )
            print(
                canonical(
                    process_pending(
                        client, pending, args.media_dir, args.stage_dir, processors, args.retry_tag
                    )
                )
            )
    except Exception as exc:
        # Never print raw request headers, credentials, or decoded source slices.
        if type(exc) in (
            ValueError,
            RuntimeError,
            FileNotFoundError,
            IsADirectoryError,
            NotADirectoryError,
        ):
            parser.exit(1, f"wat-sync failed: {type(exc).__name__}: {exc}\n")
        parser.exit(1, f"wat-sync failed: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
