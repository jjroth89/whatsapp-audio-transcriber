"""Installable CLI entrypoint (`wat-sync`) for Micélio Data Hub Conversation Sync.

Preserves low-level operations (`head`, `prepare`, `submit`, `fetch`,
`fetch-pages`, `extract`) and provides the safe local `update` workflow for
WhatsApp ZIP archives and directories. Client read/sync paths use only Python
stdlib modules so minimal reader installs (`pip install --no-deps`) work without
ML, GPU, or server dependencies. Originals never leave the local host, no
automatic consumer acknowledgments are sent, and errors never echo raw tokens,
file paths, or source contents.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections import Counter
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from whatsapp_transcriber.data_hub.archive_extract import (
    is_symlink_or_reparse,
    stage_local_source,
    validate_member_path,
)
from whatsapp_transcriber.data_hub.client import (
    Client,
    prepare,
    prepare_with_metadata,
    write_once,
)
from whatsapp_transcriber.data_hub.credentials import (
    ALLOWED_CREDENTIAL_KEYS,
    DEFAULT_CREDENTIALS_FILENAME,
    client_from_credentials,
    resolve_state_dir,
    store_dpapi_credentials,
)
from whatsapp_transcriber.data_hub.delta_artifact import (
    render_markdown,
    validate_delta,
    validate_page,
)
from whatsapp_transcriber.data_hub.postgres_journal import (
    MAX_BODY,
    canonical,
    digest,
    normalized_operation,
)
from whatsapp_transcriber.data_hub.windowed_reconciliation import (
    parse_observations_with_metadata,
)

ALIAS_SCHEMA = "wat-sync-aliases-r1"

DEFAULT_JOB_OPTIONS = {
    "ocr": False,
    "stt_model_dir": None,
    "stt_model_fingerprint": None,
    "device": "cuda",
    "compute_type": "float16",
    "batch_size": None,
    "stt_workers": None,
    "beam_size": 5,
    "language": "pt",
    "prompt_sha256": sha256(b"").hexdigest(),
    "retry_tag": None,
    "delta_base": None,
    "skip_delta": False,
    "page_size": 1000,
    "date_order": None,
    "text_only": False,
    "clean_media": False,
}


def _normalize_alias_key(name: str) -> str:
    if type(name) is not str:
        raise ValueError("invalid conversation name")
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 256:
        raise ValueError("invalid conversation name")
    return cleaned.casefold()


def _resolve_aliases_path(state_dir: Path | None = None) -> Path:
    base = resolve_state_dir(state_dir)
    target = base / "aliases.json"
    if os.path.lexists(target) and is_symlink_or_reparse(target):
        raise ValueError("aliases file symlink or reparse point not permitted")
    return target


def _load_aliases(state_dir: Path | None = None) -> dict[str, dict]:
    path = _resolve_aliases_path(state_dir)
    if not path.is_file():
        return {}
    if is_symlink_or_reparse(path):
        raise ValueError("aliases file symlink or reparse point not permitted")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        type(data) is not dict
        or data.get("schema") != ALIAS_SCHEMA
        or type(data.get("aliases")) is not dict
    ):
        raise ValueError("invalid conversation aliases file")
    cleaned: dict[str, dict] = {}
    for k, entry in data["aliases"].items():
        if (
            type(k) is not str
            or type(entry) is not dict
            or type(entry.get("label")) is not str
            or type(entry.get("conversation_id")) is not str
        ):
            raise ValueError("invalid conversation alias entry")
        cid = str(UUID(entry["conversation_id"]))
        cleaned[k] = {"label": entry["label"], "conversation_id": cid}
    return cleaned


def _save_alias(state_dir: Path | None, label: str, cid: str) -> dict:
    key = _normalize_alias_key(label)
    norm_cid = str(UUID(cid))
    clean_label = label.strip()
    path = _resolve_aliases_path(state_dir)
    if os.path.lexists(path.parent) and is_symlink_or_reparse(path.parent):
        raise ValueError("state directory symlink or reparse point not permitted")
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(path) and is_symlink_or_reparse(path):
        raise ValueError("aliases file symlink or reparse point not permitted")
    aliases = _load_aliases(state_dir)
    aliases[key] = {"label": clean_label, "conversation_id": norm_cid}
    _write_atomic(path, canonical({"schema": ALIAS_SCHEMA, "aliases": aliases}))
    return {"label": clean_label, "conversation_id": norm_cid}


def _lookup_alias(state_dir: Path | None, name: str) -> dict | None:
    key = _normalize_alias_key(name)
    return _load_aliases(state_dir).get(key)


def _resolve_conversation_state_path(
    cid: str,
    *,
    state_dir: Path | None = None,
    work_dir: Path | None = None,
) -> Path | None:
    del work_dir  # Settings are anchored in the persistent state directory, independent of work-dir.
    base = resolve_state_dir(state_dir) / "conversations"
    if os.path.lexists(base) and is_symlink_or_reparse(base):
        raise ValueError("conversation state directory symlink or reparse point not permitted")
    target = base / f"{cid}.json"
    if os.path.lexists(target) and is_symlink_or_reparse(target):
        raise ValueError("conversation state file symlink or reparse point not permitted")
    return target


def _load_conversation_date_order(state_file: Path | None, cid: str) -> str | None:
    if state_file is None or not state_file.is_file():
        return None
    if is_symlink_or_reparse(state_file):
        raise ValueError("conversation state file symlink or reparse point not permitted")
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if type(data) is not dict or data.get("conversation_id") != cid:
        raise ValueError("invalid conversation sync settings file")
    order = data.get("date_order")
    if order is not None and order not in ("dmy", "mdy"):
        raise ValueError("invalid saved date_order in conversation sync settings")
    return order


def _save_conversation_date_order(
    state_file: Path | None, cid: str, date_order: str | None
) -> None:
    if state_file is None or date_order not in ("dmy", "mdy"):
        return
    if os.path.lexists(state_file.parent) and is_symlink_or_reparse(state_file.parent):
        raise ValueError("conversation state directory symlink or reparse point not permitted")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(state_file) and is_symlink_or_reparse(state_file):
        raise ValueError("conversation state file symlink or reparse point not permitted")
    _write_atomic(
        state_file,
        canonical({"conversation_id": cid, "date_order": date_order}),
    )


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _add_extract_flags(parser: argparse.ArgumentParser, *, for_update: bool = False) -> None:
    d_device = None if for_update else "cuda"
    d_ctype = None if for_update else "float16"
    d_batch = None
    d_beam = None if for_update else 5
    d_lang = None if for_update else "pt"
    d_ocr = None if for_update else False

    parser.add_argument("--stt-model-dir", type=Path, default=None)
    parser.add_argument("--ocr", action="store_true", default=d_ocr)
    parser.add_argument("--device", choices=("cuda", "cpu", "auto"), default=d_device)
    parser.add_argument("--compute-type", default=d_ctype)
    parser.add_argument("--batch-size", type=int, default=d_batch)
    parser.add_argument("--stt-workers", type=int, default=None)
    parser.add_argument("--beam-size", type=int, default=d_beam)
    parser.add_argument("--language", default=d_lang)
    parser.add_argument("--prompt-file", type=Path, default=None)
    parser.add_argument("--retry-tag", default=None)


def _load_local_extract():
    from whatsapp_transcriber.data_hub.local_extract import (
        NativeProcessors,
        model_fingerprint,
        process_pending,
    )

    return NativeProcessors, model_fingerprint, process_pending


def _resolve_job_options(args: argparse.Namespace) -> tuple[dict, str]:
    if getattr(args, "text_only", False) and (
        getattr(args, "ocr", False) or getattr(args, "stt_model_dir", None) is not None
    ):
        raise ValueError("--text-only cannot be combined with --ocr or --stt-model-dir")

    prompt_file = getattr(args, "prompt_file", None)
    prompt = prompt_file.read_text(encoding="utf-8") if prompt_file is not None else ""
    prompt_hash = sha256(prompt.encode("utf-8")).hexdigest()

    stt_dir_arg = getattr(args, "stt_model_dir", None)
    stt_dir_str = None
    stt_fp = None
    if stt_dir_arg is not None:
        _, model_fingerprint, _ = _load_local_extract()
        resolved_model = Path(stt_dir_arg).resolve(strict=True)
        stt_fp = model_fingerprint(resolved_model)
        stt_dir_str = str(resolved_model)

    job = {
        "ocr": bool(getattr(args, "ocr", None)),
        "stt_model_dir": stt_dir_str,
        "stt_model_fingerprint": stt_fp,
        "device": getattr(args, "device", None) or DEFAULT_JOB_OPTIONS["device"],
        "compute_type": getattr(args, "compute_type", None) or DEFAULT_JOB_OPTIONS["compute_type"],
        "batch_size": getattr(args, "batch_size", None),
        "stt_workers": getattr(args, "stt_workers", None),
        "beam_size": (
            args.beam_size
            if getattr(args, "beam_size", None) is not None
            else DEFAULT_JOB_OPTIONS["beam_size"]
        ),
        "language": getattr(args, "language", None) or DEFAULT_JOB_OPTIONS["language"],
        "prompt_sha256": prompt_hash,
        "retry_tag": getattr(args, "retry_tag", None),
        "delta_base": getattr(args, "delta_base", None),
        "skip_delta": bool(getattr(args, "skip_delta", None)),
        "page_size": (
            args.page_size
            if getattr(args, "page_size", None) is not None
            else DEFAULT_JOB_OPTIONS["page_size"]
        ),
        "date_order": getattr(args, "date_order", None),
        "text_only": bool(getattr(args, "text_only", False)),
        "clean_media": bool(getattr(args, "clean_media", False)),
    }
    if job["page_size"] < 1:
        raise ValueError("invalid page size")
    return job, prompt


def _reconstruct_and_validate_job(args: argparse.Namespace, state: dict, prompt_path: Path) -> tuple[dict, str]:
    saved = state.get("job")
    if type(saved) is not dict or set(saved) != set(DEFAULT_JOB_OPTIONS):
        raise ValueError("invalid saved job configuration")

    for field in ("device", "compute_type", "batch_size", "stt_workers", "beam_size", "language", "retry_tag", "delta_base", "page_size", "date_order"):
        explicit = getattr(args, field, None)
        if explicit is not None and explicit != saved[field]:
            raise ValueError("explicit resume option conflicts with saved job configuration")

    if getattr(args, "ocr", None) is True and not saved["ocr"]:
        raise ValueError("explicit --ocr conflicts with saved job configuration")
    if getattr(args, "skip_delta", None) is True and not saved["skip_delta"]:
        raise ValueError("explicit --skip-delta conflicts with saved job configuration")
    if getattr(args, "text_only", False) and not saved["text_only"]:
        raise ValueError("explicit --text-only conflicts with saved job configuration")
    if getattr(args, "text_only", False) and (
        getattr(args, "ocr", False) or getattr(args, "stt_model_dir", None) is not None
    ):
        raise ValueError("--text-only cannot be combined with --ocr or --stt-model-dir")
    if getattr(args, "clean_media", False) and not saved["clean_media"]:
        raise ValueError("explicit --clean-media conflicts with saved job configuration")

    stt_arg = getattr(args, "stt_model_dir", None)
    if stt_arg is not None:
        _, model_fingerprint, _ = _load_local_extract()
        resolved_model = Path(stt_arg).resolve(strict=True)
        if str(resolved_model) != saved["stt_model_dir"]:
            raise ValueError("explicit --stt-model-dir conflicts with saved job configuration")
        if model_fingerprint(resolved_model) != saved["stt_model_fingerprint"]:
            raise ValueError("model directory fingerprint changed since job preparation")
    elif saved["stt_model_dir"] is not None and state.get("status") not in ("extracted", "completed"):
        _, model_fingerprint, _ = _load_local_extract()
        resolved_model = Path(saved["stt_model_dir"]).resolve(strict=True)
        if model_fingerprint(resolved_model) != saved["stt_model_fingerprint"]:
            raise ValueError("saved model directory fingerprint changed")

    prompt = ""
    if saved["prompt_sha256"] != DEFAULT_JOB_OPTIONS["prompt_sha256"]:
        if not prompt_path.is_file() or is_symlink_or_reparse(prompt_path):
            raise ValueError("saved job prompt artifact missing")
        prompt = prompt_path.read_text(encoding="utf-8")
        if sha256(prompt.encode("utf-8")).hexdigest() != saved["prompt_sha256"]:
            raise ValueError("saved job prompt checksum mismatch")
    elif prompt_path.exists():
        raise ValueError("unexpected job prompt artifact")

    prompt_file = getattr(args, "prompt_file", None)
    if prompt_file is not None:
        supplied_hash = sha256(prompt_file.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
        if supplied_hash != saved["prompt_sha256"]:
            raise ValueError("explicit --prompt-file conflicts with saved job configuration")

    return dict(saved), prompt


def _verify_existing_delta(
    delta_dir: Path, cid: str, state: dict
) -> dict | None:
    mode = state.get("delta_mode")
    if mode in (None, "none"):
        return None
    d_base = state.get("pinned_delta_base")
    d_target = state.get("pinned_delta_target")
    if type(d_base) is not int or type(d_target) is not int:
        raise ValueError("invalid pinned delta bounds")
    if mode == "single":
        jpath = delta_dir / "delta.json"
        mpath = delta_dir / "delta.md"
        if not jpath.is_file() or not mpath.is_file():
            raise ValueError("completed delta artifacts missing")
        delta = json.loads(jpath.read_text(encoding="utf-8"))
        validate_delta(delta, cid, d_base, d_target)
        if delta["sha256"] != state.get("delta_sha256"):
            raise ValueError("saved delta digest mismatch")
        if mpath.read_bytes() != render_markdown(delta).encode("utf-8"):
            raise ValueError("saved delta markdown does not match verified JSON")
        return {
            "mode": "single",
            "base": d_base,
            "target": d_target,
            "sha256": delta["sha256"],
            "json_path": str(jpath),
            "markdown_path": str(mpath),
        }
    if mode == "paginated":
        manifest_path = delta_dir / "range-manifest.json"
        if not manifest_path.is_file():
            raise ValueError("completed range-manifest.json missing")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            manifest.get("conversation_id") != cid
            or manifest.get("base") != d_base
            or manifest.get("target") != d_target
            or manifest.get("range_sha256") != state.get("delta_sha256")
            or manifest.get("acknowledged") is not False
        ):
            raise ValueError("saved paginated range manifest invalid")
        page_count = manifest.get("page_count")
        if type(page_count) is not int or page_count < 1:
            raise ValueError("invalid paginated manifest page count")
        for idx in range(1, page_count + 1):
            pjson = delta_dir / f"page-{idx:06d}.json"
            if not pjson.is_file():
                raise ValueError("missing verified page artifact")
            page = json.loads(pjson.read_text(encoding="utf-8"))
            validate_page(page, cid, d_base, d_target, page["after_sequence"])
            if page["range_sha256"] != manifest["range_sha256"]:
                raise ValueError("page range digest mismatch")
        return {
            "mode": "paginated",
            **manifest,
            "manifest_path": str(manifest_path),
        }
    raise ValueError("unknown saved delta mode")


def _build_summary(
    cid: str,
    state: dict,
    receipt: dict,
    pending_path: Path,
    receipt_path: Path,
    delta_info: dict | None,
) -> dict:
    return {
        "conversation_id": cid,
        "status": state["status"],
        "head_before": state["head_before"],
        "current_revision": state["current_revision"],
        "import_id": receipt["import_id"],
        "new_count": len(receipt["new_ids"]),
        "match_count": len(receipt["matches"]),
        "conflict_count": len(receipt["conflict_ids"]),
        "pending_path": str(pending_path),
        "receipt_path": str(receipt_path),
        "reconciliation": state.get("reconciliation"),
        "extraction": state.get("extraction_counts"),
        "delta": delta_info,
        "media_cleaned": bool(state.get("media_cleaned", False)),
        "acknowledged": False,
    }


def _make_client(args: argparse.Namespace) -> Client:
    return client_from_credentials(
        getattr(args, "credentials_file", None),
        state_dir=getattr(args, "state_dir", None),
    )


def _resolve_target_conversation(
    args: argparse.Namespace,
    get_client,
    *,
    state_dir: Path | None,
    dry_run: bool,
) -> tuple[str | None, str | None, str]:
    conv_arg = getattr(args, "conversation", None)
    name_arg = getattr(args, "name", None)
    create_flag = bool(getattr(args, "create", False))
    resume_flag = bool(getattr(args, "resume", False))

    if bool(conv_arg) == bool(name_arg):
        raise ValueError("specify exactly one of --conversation or --name")
    if create_flag and conv_arg:
        raise ValueError("--create cannot be combined with --conversation")
    if create_flag and resume_flag:
        raise ValueError("--create cannot be combined with --resume")

    if conv_arg:
        return str(UUID(conv_arg)), None, "update"

    key = _normalize_alias_key(name_arg)
    clean_name = name_arg.strip()
    local = _lookup_alias(state_dir, clean_name)
    if local is not None:
        return local["conversation_id"], local["label"], "update"

    client = get_client()
    remote = client.list_conversations()
    matches = [
        item
        for item in remote
        if isinstance(item, dict)
        and isinstance(item.get("label"), str)
        and item["label"].strip().casefold() == key
    ]
    if len(matches) > 1:
        raise ValueError("ambiguous conversation label; specify --conversation UUID")
    if len(matches) == 1:
        cid = str(UUID(matches[0]["conversation_id"]))
        label = matches[0]["label"].strip()
        if not dry_run:
            _save_alias(state_dir, label, cid)
        return cid, label, "update"
    if create_flag:
        if dry_run:
            return None, clean_name, "create"
        created = client.create_conversation(clean_name, f"wat-sync-name:{key}")
        _save_alias(state_dir, created["label"], created["conversation_id"])
        return created["conversation_id"], created["label"], "create"
    raise ValueError("unknown conversation name; pass --create to provision or use --conversation UUID")


def _cleanup_staged_media(source_dir: Path, stage_dir: Path) -> None:
    media_dir = source_dir / "media"
    for target in (media_dir, stage_dir):
        if not os.path.lexists(target):
            continue
        if is_symlink_or_reparse(target):
            raise ValueError("refusing to remove symlink or reparse point during media cleanup")
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()


def run_update(
    args: argparse.Namespace,
    *,
    client_factory=None,
    processors_factory=None,
) -> dict:
    """Run fresh, dry-run, or resumed local ZIP/folder sync update without automatic ack."""
    if client_factory is None:
        client_factory = lambda: _make_client(args)

    cached_client: Client | None = None

    def get_client() -> Client:
        nonlocal cached_client
        if cached_client is None:
            cached_client = client_factory()
        return cached_client

    state_dir = getattr(args, "state_dir", None)
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run and args.resume:
        raise ValueError("--dry-run cannot be combined with --resume")

    if dry_run:
        if args.source is None:
            raise ValueError("--source is required for --dry-run")
        job, _ = _resolve_job_options(args)
        cid, label, planned_action = _resolve_target_conversation(
            args, get_client, state_dir=state_dir, dry_run=True
        )
        head_before = get_client().head(cid) if cid is not None else None
        if args.base is not None and head_before is not None and args.base != head_before:
            raise ValueError("explicit --base does not match remote head")
        with tempfile.TemporaryDirectory(prefix="wat-sync-dry-run-") as td:
            staged = stage_local_source(args.source, Path(td) / "source")
            raw = staged.chat_path.read_bytes()
            text = raw.decode("utf-8-sig")
            saved_date_order = None
            if cid is not None:
                conv_state_path = _resolve_conversation_state_path(cid, state_dir=state_dir)
                saved_date_order = _load_conversation_date_order(conv_state_path, cid)
            effective_date_order = (
                job["date_order"] if job["date_order"] is not None else saved_date_order
            )
            obs_rows, reconciliation = parse_observations_with_metadata(
                text, date_order=effective_date_order
            )
            type_counts = Counter(
                (r.attachment_type or "other") for r in obs_rows if r.attachment_filename
            )
            return {
                "dry_run": True,
                "planned_action": planned_action,
                "conversation_id": cid,
                "label": label,
                "head_before": head_before,
                "observation_count": len(obs_rows),
                "reconciliation": reconciliation,
                "media": {
                    "staged_file_count": max(0, staged.file_count - 1),
                    "attachments_by_type": dict(sorted(type_counts.items())),
                    "text_only": job["text_only"],
                    "planned_ocr": bool(job["ocr"] and not job["text_only"]),
                    "planned_stt": bool(job["stt_model_dir"] and not job["text_only"]),
                    "clean_media": job["clean_media"],
                },
                "acknowledged": False,
            }

    if not args.resume:
        if args.source is None:
            raise ValueError("--source is required for a fresh update")
        job, prompt = _resolve_job_options(args)

    cid, _, _ = _resolve_target_conversation(
        args, get_client, state_dir=state_dir, dry_run=False
    )
    assert cid is not None
    work_dir = Path(args.work_dir)
    if os.path.lexists(work_dir) and is_symlink_or_reparse(work_dir):
        raise ValueError("work directory symlink or reparse point not permitted")

    state_path = work_dir / "sync-state.json"
    pending_path = work_dir / "pending-import.json"
    receipt_path = work_dir / "commit-receipt.json"
    prompt_path = work_dir / "job-prompt.txt"
    source_dir = work_dir / "source"
    stage_dir = work_dir / "stage"
    delta_dir = work_dir / "delta"

    if not args.resume:
        existing = [
            p
            for p in (
                state_path,
                pending_path,
                receipt_path,
                prompt_path,
                source_dir,
                stage_dir,
                delta_dir,
            )
            if os.path.lexists(p)
        ]
        if existing:
            raise ValueError(
                "work directory already contains sync state; pass --resume or use a fresh directory"
            )
        work_dir.mkdir(parents=True, exist_ok=True)
        pre_state = {
            "conversation_id": cid,
            "status": "staging",
            "job": job,
            "media_cleaned": False,
            "acknowledged": False,
        }
        _write_atomic(state_path, canonical(pre_state))
        if prompt:
            write_once(prompt_path, prompt)

        staged = stage_local_source(args.source, source_dir)
        client = get_client()
        head_before = client.head(cid)
        if args.base is not None and args.base != head_before:
            raise ValueError("explicit --base does not match remote head")
        conv_state_path = _resolve_conversation_state_path(
            cid, state_dir=state_dir, work_dir=work_dir
        )
        saved_date_order = _load_conversation_date_order(conv_state_path, cid)
        effective_date_order = (
            job["date_order"] if job["date_order"] is not None else saved_date_order
        )
        pending, reconciliation = prepare_with_metadata(
            cid,
            head_before,
            staged.chat_path,
            staged.media_dir,
            date_order=effective_date_order,
        )
        resolved_date_order = reconciliation["date_order"]
        if resolved_date_order is not None:
            job = {**job, "date_order": resolved_date_order}
            _save_conversation_date_order(conv_state_path, cid, resolved_date_order)
        expected_import_id = digest(
            {
                "conversation_id": cid,
                "projection": pending["operation"]["projection"],
                "observations": pending["operation"]["observations"],
            }
        )
        write_once(pending_path, canonical(pending))
        state = {
            "conversation_id": cid,
            "status": "prepared",
            "base": head_before,
            "head_before": head_before,
            "request_key": pending["operation"]["request_key"],
            "import_id": expected_import_id,
            "source_sha256": pending["operation"]["source_sha256"],
            "chat_filename": staged.chat_path.name,
            "media_file_count": max(0, staged.file_count - 1),
            "job": job,
            "reconciliation": reconciliation,
            "extraction_counts": None,
            "pinned_delta_base": None,
            "pinned_delta_target": None,
            "delta_mode": None,
            "delta_sha256": None,
            "target_revision": None,
            "current_revision": None,
            "media_cleaned": False,
            "acknowledged": False,
        }
        _write_atomic(state_path, canonical(state))
        staged_media_dir = staged.media_dir
    else:
        for p in (work_dir, source_dir, source_dir / "media", stage_dir, delta_dir):
            if os.path.lexists(p) and is_symlink_or_reparse(p):
                raise ValueError("work directory child symlink or reparse point not permitted")
        if not state_path.is_file():
            raise ValueError("work directory lacks sync-state.json for --resume")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("status") == "staging":
            raise ValueError(
                "incomplete pre-commit staging in work directory; start in a fresh directory"
            )
        if not pending_path.is_file() or not source_dir.is_dir():
            raise ValueError("work directory lacks complete resumable sync state")
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        if type(pending) is not dict or set(pending) != {"conversation_id", "operation"}:
            raise ValueError("invalid stored pending proposal")
        if state.get("conversation_id") != cid or pending.get("conversation_id") != cid:
            raise ValueError("work directory conversation does not match --conversation")
        op = pending["operation"]
        if "kind" in op:
            raise ValueError("invalid stored operation payload")
        normalized_operation({"kind": "import", **op})
        expected_import_id = digest(
            {
                "conversation_id": cid,
                "projection": op["projection"],
                "observations": op["observations"],
            }
        )
        if op.get("request_key") != state.get("request_key") or expected_import_id != state.get("import_id"):
            raise ValueError("pending proposal identity mismatches sync state")
        if args.base is not None and args.base != op.get("base"):
            raise ValueError("explicit --base does not match pending proposal")

        job, prompt = _reconstruct_and_validate_job(args, state, prompt_path)

        chat_name_raw = state.get("chat_filename")
        chat_name = validate_member_path(str(chat_name_raw or ""))
        source_resolved = source_dir.resolve(strict=True)
        staged_chat = (source_resolved / chat_name).resolve(strict=False)
        if staged_chat.parent != source_resolved or is_symlink_or_reparse(staged_chat) or not staged_chat.is_file():
            raise ValueError("staged chat export missing or unsafe")
        if sha256(staged_chat.read_bytes()).hexdigest() != op.get("source_sha256"):
            raise ValueError("staged chat checksum mismatches pending proposal")

        if state.get("status") == "completed" and state.get("media_cleaned") is True:
            staged_media_dir = source_resolved / "media"
        else:
            staged_media_dir = (source_resolved / "media").resolve(strict=True)
            if not staged_media_dir.is_dir() or staged_media_dir.parent != source_resolved:
                raise ValueError("staged media directory missing or unsafe")
            if (
                prepare(
                    cid,
                    op["base"],
                    staged_chat,
                    staged_media_dir,
                    date_order=job["date_order"],
                )["operation"]
                != op
            ):
                raise ValueError("staged source observations or attachment hashes do not match pending proposal")

        if args.source is not None:
            with tempfile.TemporaryDirectory(prefix="wat-sync-verify-") as tmp:
                check = stage_local_source(args.source, Path(tmp) / "src")
                rechecked = prepare(
                    cid,
                    op["base"],
                    check.chat_path,
                    check.media_dir,
                    date_order=job["date_order"],
                )
                if rechecked["operation"] != op:
                    raise ValueError(
                        "supplied --source observations or attachments differ from pending sync state"
                    )

        if state.get("status") == "completed":
            if not receipt_path.is_file():
                raise ValueError("completed state missing commit receipt")
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if receipt.get("import_id") != expected_import_id:
                raise ValueError("stored commit receipt mismatches pending proposal")
            delta_info = (
                None
                if job["skip_delta"]
                else _verify_existing_delta(delta_dir, cid, state)
            )
            return _build_summary(
                cid, state, receipt, pending_path, receipt_path, delta_info
            )

        client = get_client()

    # Commit phase (idempotent even after unknown prior response).
    if receipt_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt.get("import_id") != expected_import_id:
            raise ValueError("stored commit receipt mismatches pending proposal")
    else:
        receipt = client.submit(pending)
        stored_receipt = (
            {**receipt, "reconciliation": state["reconciliation"]}
            if state.get("reconciliation") is not None
            else receipt
        )
        write_once(receipt_path, canonical(stored_receipt))

    if state.get("status") in ("prepared", "staging"):
        state = {
            **state,
            "status": "committed",
            "target_revision": receipt["target"],
        }
        _write_atomic(state_path, canonical(state))

    # Local extraction phase (skipped if already recorded before interruption).
    if state.get("status") == "committed":
        extraction_counts = None
        if not job["text_only"] and (job["stt_model_dir"] or job["ocr"]):
            NativeProcessors, _, process_pending = _load_local_extract()
            if processors_factory is None:
                processors_factory = NativeProcessors
            processors = processors_factory(
                model_dir=job["stt_model_dir"],
                ocr=job["ocr"],
                device=job["device"],
                compute_type=job["compute_type"],
                batch_size=job["batch_size"],
                beam_size=job["beam_size"],
                language=job["language"],
                prompt=prompt,
                stt_workers=job["stt_workers"],
            )
            extraction_counts = process_pending(
                client,
                pending,
                staged_media_dir,
                stage_dir,
                processors,
                job["retry_tag"],
            )
        pinned_base = (
            job["delta_base"] if job["delta_base"] is not None else state["head_before"]
        )
        pinned_target = client.head(cid)
        state = {
            **state,
            "status": "extracted",
            "extraction_counts": extraction_counts,
            "pinned_delta_base": pinned_base,
            "pinned_delta_target": pinned_target,
            "current_revision": pinned_target,
        }
        _write_atomic(state_path, canonical(state))

    # Delta fetch phase using strictly pinned (base, target) from state.
    pinned_base = state["pinned_delta_base"]
    pinned_target = state["pinned_delta_target"]
    delta_info = None
    delta_mode = "none"
    delta_sha256 = None

    if not job["skip_delta"] and (
        pinned_target > pinned_base or job["delta_base"] is not None
    ):
        delta_dir.mkdir(parents=True, exist_ok=True)
        if state.get("delta_mode") == "paginated" or (
            delta_dir / "range-manifest.json"
        ).exists():
            delta_mode = "paginated"
            manifest = client.fetch_pages(
                cid, pinned_base, pinned_target, delta_dir, limit=job["page_size"]
            )
            delta_sha256 = manifest["range_sha256"]
            delta_info = {
                "mode": "paginated",
                **manifest,
                "manifest_path": str(delta_dir / "range-manifest.json"),
            }
        else:
            try:
                delta = client.delta(cid, pinned_base, pinned_target)
                json_path = delta_dir / "delta.json"
                md_path = delta_dir / "delta.md"
                write_once(json_path, canonical(delta))
                write_once(md_path, render_markdown(delta))
                delta_mode = "single"
                delta_sha256 = delta["sha256"]
                delta_info = {
                    "mode": "single",
                    "base": pinned_base,
                    "target": pinned_target,
                    "sha256": delta["sha256"],
                    "json_path": str(json_path),
                    "markdown_path": str(md_path),
                }
            except RuntimeError:
                delta_mode = "paginated"
                manifest = client.fetch_pages(
                    cid, pinned_base, pinned_target, delta_dir, limit=job["page_size"]
                )
                delta_sha256 = manifest["range_sha256"]
                delta_info = {
                    "mode": "paginated",
                    **manifest,
                    "manifest_path": str(delta_dir / "range-manifest.json"),
                }

    state = {
        **state,
        "status": "completed",
        "delta_mode": delta_mode,
        "delta_sha256": delta_sha256,
        "target_revision": receipt["target"],
        "current_revision": pinned_target,
        "acknowledged": False,
    }
    _write_atomic(state_path, canonical(state))
    if job["clean_media"] and not state.get("media_cleaned"):
        _cleanup_staged_media(source_dir, stage_dir)
        state = {**state, "media_cleaned": True}
        _write_atomic(state_path, canonical(state))
    return _build_summary(cid, state, receipt, pending_path, receipt_path, delta_info)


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
    p.add_argument("--credentials-file", type=Path, default=None)
    p.add_argument("--state-dir", type=Path, default=None)

    p = sub.add_parser("prepare", help="Prepare a local text/hash import proposal.")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--chat", type=Path, required=True)
    p.add_argument("--media-dir", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--date-order", choices=("dmy", "mdy"), default=None)
    p.add_argument("--state-dir", type=Path, default=None)

    p = sub.add_parser("submit", help="Submit a prepared pending proposal.")
    p.add_argument("--pending", type=Path, required=True)
    p.add_argument("--receipt", type=Path, required=True)
    p.add_argument("--credentials-file", type=Path, default=None)
    p.add_argument("--state-dir", type=Path, default=None)

    p = sub.add_parser("fetch", help="Fetch and verify a revision delta JSON + Markdown.")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--target", type=int)
    p.add_argument("--json-out", type=Path, required=True)
    p.add_argument("--markdown-out", type=Path, required=True)
    p.add_argument("--credentials-file", type=Path, default=None)
    p.add_argument("--state-dir", type=Path, default=None)

    p = sub.add_parser("fetch-pages", help="Stream and verify a paginated revision range.")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--target", type=int)
    p.add_argument("--page-size", type=int, default=1000)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--credentials-file", type=Path, default=None)
    p.add_argument("--state-dir", type=Path, default=None)

    p = sub.add_parser("extract", help="Run local STT/OCR enrichment for committed observations.")
    p.add_argument("--pending", type=Path, required=True)
    p.add_argument("--media-dir", type=Path, required=True)
    p.add_argument("--stage-dir", type=Path, required=True)
    p.add_argument("--credentials-file", type=Path, default=None)
    p.add_argument("--state-dir", type=Path, default=None)
    _add_extract_flags(p, for_update=False)

    p_conv = sub.add_parser("conversations", help="List or provision remote conversations and local aliases.")
    conv_sub = p_conv.add_subparsers(dest="conversations_command", required=True)
    p_cl = conv_sub.add_parser("list", help="List authorized remote conversations.")
    p_cl.add_argument("--credentials-file", type=Path, default=None)
    p_cl.add_argument("--state-dir", type=Path, default=None)
    p_cc = conv_sub.add_parser("create", help="Idempotently create a conversation and save a local alias.")
    p_cc.add_argument("--name", required=True)
    p_cc.add_argument("--idempotency-key", default=None)
    p_cc.add_argument("--credentials-file", type=Path, default=None)
    p_cc.add_argument("--state-dir", type=Path, default=None)

    p_auth = sub.add_parser("auth", help="Manage native Windows DPAPI credentials.")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True)
    p_as = auth_sub.add_parser("store", help="Encrypt and store MAS_DATA_HUB_* credentials using Windows DPAPI.")
    p_as.add_argument("--credentials-file", type=Path, default=None)
    p_as.add_argument("--state-dir", type=Path, default=None)
    p_as.add_argument("--from-stdin-json", action="store_true")

    p = sub.add_parser(
        "update",
        help="Safely stage a local WhatsApp ZIP or directory, submit, optionally extract, and fetch verified delta.",
    )
    p.add_argument("--conversation", default=None)
    p.add_argument("--name", default=None)
    p.add_argument("--create", action="store_true")
    p.add_argument("--source", type=Path, default=None)
    p.add_argument("--work-dir", type=Path, required=True)
    p.add_argument("--base", type=int, default=None)
    p.add_argument("--delta-base", type=int, default=None)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--page-size", type=int, default=None)
    p.add_argument("--skip-delta", action="store_true", default=None)
    p.add_argument("--date-order", choices=("dmy", "mdy"), default=None)
    p.add_argument("--state-dir", type=Path, default=None)
    p.add_argument("--credentials-file", type=Path, default=None)
    p.add_argument("--text-only", action="store_true", default=False)
    p.add_argument("--clean-media", action="store_true", default=False)
    p.add_argument("--dry-run", action="store_true", default=False)
    _add_extract_flags(p, for_update=True)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            cid = str(UUID(args.conversation))
            conv_state_path = _resolve_conversation_state_path(
                cid, state_dir=args.state_dir
            )
            saved_date_order = _load_conversation_date_order(conv_state_path, cid)
            effective_date_order = (
                args.date_order if args.date_order is not None else saved_date_order
            )
            pending, reconciliation = prepare_with_metadata(
                args.conversation,
                args.base,
                args.chat,
                args.media_dir,
                date_order=effective_date_order,
            )
            _save_conversation_date_order(
                conv_state_path, cid, reconciliation["date_order"]
            )
            write_once(args.out, canonical(pending))
            norm_count = len(reconciliation["system_event_normalizations"])
            if norm_count:
                print(
                    f"Prepared text-only proposal ({norm_count} bounded system-event timestamp inversion(s) normalized); not committed."
                )
            else:
                print("Prepared text-only proposal; not committed.")
            return

        if args.command == "extract" and not args.stt_model_dir and not args.ocr:
            parser.error("select --stt-model-dir and/or --ocr")

        if args.command == "auth":
            if args.auth_command == "store":
                if args.from_stdin_json:
                    payload = json.loads(sys.stdin.read())
                else:
                    payload = {
                        k: os.environ[k]
                        for k in sorted(ALLOWED_CREDENTIAL_KEYS)
                        if os.environ.get(k)
                    }
                target = (
                    Path(args.credentials_file)
                    if args.credentials_file is not None
                    else Path(os.environ["WAT_SYNC_DPAPI_FILE"])
                    if os.environ.get("WAT_SYNC_DPAPI_FILE")
                    else resolve_state_dir(args.state_dir) / DEFAULT_CREDENTIALS_FILENAME
                )
                print(canonical(store_dpapi_credentials(target, payload)))
                return

        if args.command == "update":
            summary = run_update(args)
            print(canonical(summary))
            return

        client = _make_client(args)
        if args.command == "conversations":
            if args.conversations_command == "list":
                print(canonical({"conversations": client.list_conversations()}))
            elif args.conversations_command == "create":
                key = _normalize_alias_key(args.name)
                ikey = args.idempotency_key or f"wat-sync-name:{key}"
                created = client.create_conversation(args.name.strip(), ikey)
                _save_alias(args.state_dir, created["label"], created["conversation_id"])
                print(canonical(created))
            return
        if args.command == "submit":
            if args.pending.stat().st_size > MAX_BODY:
                raise ValueError("pending proposal exceeds bound")
            result = client.submit(json.loads(args.pending.read_text(encoding="utf-8")))
            write_once(args.receipt, canonical(result))
            print("Commit receipt verified; pending proposal retained.")
        elif args.command == "head":
            rev = client.head(args.conversation)
            if args.as_json:
                print(
                    canonical(
                        {"conversation_id": str(UUID(args.conversation)), "revision": rev}
                    )
                )
            else:
                print(rev)
        elif args.command == "fetch-pages":
            print(
                canonical(
                    client.fetch_pages(
                        args.conversation,
                        args.base,
                        args.target,
                        args.out_dir,
                        args.page_size,
                    )
                )
            )
        elif args.command == "fetch":
            result = client.delta(args.conversation, args.base, args.target)
            write_once(args.json_out, canonical(result))
            write_once(args.markdown_out, render_markdown(result))
            print("Delta verified and rendered; no consumer acknowledgment sent.")
        elif args.command == "extract":
            NativeProcessors, _, process_pending = _load_local_extract()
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
            print(
                canonical(
                    process_pending(
                        client,
                        pending,
                        args.media_dir,
                        args.stage_dir,
                        processors,
                        args.retry_tag,
                    )
                )
            )
    except Exception as exc:
        # Never echo raw filenames, OS path exceptions, tokens, or decoded source content.
        if type(exc) in (ValueError, RuntimeError):
            parser.exit(1, f"wat-sync failed: {type(exc).__name__}: {exc}\n")
        parser.exit(1, f"wat-sync failed: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
