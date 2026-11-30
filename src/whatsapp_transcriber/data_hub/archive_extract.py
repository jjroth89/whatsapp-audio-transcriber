"""Hardened local-only ZIP archive and folder staging for `wat-sync`.

Rejects traversal, absolute paths, Windows drive letters, UNC paths, NUL/control
characters, symlinks, duplicate/casefold-colliding basenames, and zip-bomb
size/entry bounds. Staged outputs stay local; originals never leave the host.
"""
from __future__ import annotations

import os
import re
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_ARCHIVE_ENTRIES = 5000
MAX_MEMBER_BYTES = 128 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
_IGNORED_TXT = frozenset({"requirements.txt", "vocab.txt", "license.txt"})


@dataclass(frozen=True)
class StagedSource:
    """Result of local ZIP or folder staging."""

    chat_path: Path
    media_dir: Path
    file_count: int
    total_bytes: int


def _choose_chat_name(names: list[str]) -> str:
    chat_txt = [name for name in names if name.casefold() == "_chat.txt"]
    if len(chat_txt) == 1:
        return chat_txt[0]
    preferred = [
        name
        for name in names
        if Path(name).suffix.lower() == ".txt" and name.casefold() not in _IGNORED_TXT
    ]
    if len(preferred) != 1:
        raise ValueError(
            f"expected exactly one WhatsApp .txt export, found {len(preferred)}"
        )
    return preferred[0]


def validate_member_path(raw_name: str, *, is_dir: bool = False) -> str:
    """Validate an archive member path and return its safe basename (or '' for dir)."""
    if not isinstance(raw_name, str) or not raw_name:
        raise ValueError("empty archive entry path")
    if "\x00" in raw_name or any(ord(ch) < 32 for ch in raw_name):
        raise ValueError("control character in archive path")
    if raw_name.startswith(("/", "\\")):
        raise ValueError("absolute archive path not permitted")
    if raw_name.startswith(("//", "\\\\")):
        raise ValueError("UNC archive path not permitted")
    if "\\" in raw_name:
        raise ValueError("backslash separator in archive path not permitted")
    if ":" in raw_name or re.match(r"^[A-Za-z]:", raw_name):
        raise ValueError("drive prefix or colon in archive path not permitted")

    stripped = raw_name.rstrip("/")
    if not stripped:
        raise ValueError("empty archive entry path")
    segments = stripped.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise ValueError("unsafe archive path segment")
    if is_dir:
        return ""
    return segments[-1]


def _copy_bounded_stream(src, dst_path: Path, max_bytes: int) -> int:
    written = 0
    with dst_path.open("xb") as dst:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                raise ValueError("entry exceeds allowed uncompressed byte bound")
            dst.write(chunk)
    return written


def stage_zip_source(
    zip_path: Path | str,
    dest_dir: Path | str,
    *,
    max_entries: int = MAX_ARCHIVE_ENTRIES,
    max_member_bytes: int = MAX_MEMBER_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> StagedSource:
    """Safely extract a local WhatsApp ZIP export into `dest_dir`."""
    zp = Path(zip_path)
    if zp.is_symlink() or not zp.is_file():
        raise ValueError("source ZIP must be a regular local file")

    dest = Path(dest_dir)
    media_dir = dest / "media"
    dest.mkdir(parents=True, exist_ok=True)
    media_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve(strict=True)
    media_resolved = media_dir.resolve(strict=True)

    members: list[tuple[zipfile.ZipInfo, str]] = []
    seen_casefold: set[str] = set()
    declared_total = 0

    with zipfile.ZipFile(zp, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ValueError("archive exceeds maximum entry count")
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise ValueError("archive symlink entry not permitted")
            fname = validate_member_path(info.filename, is_dir=info.is_dir())
            if info.is_dir():
                continue
            if info.file_size < 0 or info.file_size > max_member_bytes:
                raise ValueError("archive member exceeds maximum size bound")
            declared_total += info.file_size
            if declared_total > max_total_bytes:
                raise ValueError("archive exceeds total uncompressed size bound")
            folded = fname.casefold()
            if folded in seen_casefold:
                raise ValueError(f"duplicate or casefold-colliding basename: {fname}")
            seen_casefold.add(folded)
            members.append((info, fname))

        if not members:
            raise ValueError("archive contains no files")

        chat_name = _choose_chat_name([fname for _, fname in members])
        chat_path: Path | None = None
        actual_total = 0

        for info, fname in members:
            is_chat = fname == chat_name
            parent_dir = dest_resolved if is_chat else media_resolved
            target = (parent_dir / fname).resolve(strict=False)
            if target.parent != parent_dir:
                raise ValueError("resolved target escapes staging root")
            remaining = max_total_bytes - actual_total
            bound = min(max_member_bytes, remaining)
            with zf.open(info, "r") as src:
                written = _copy_bounded_stream(src, target, bound)
            actual_total += written
            if is_chat:
                chat_path = target

    if chat_path is None:
        raise ValueError("WhatsApp chat export missing after extraction")
    return StagedSource(
        chat_path=chat_path,
        media_dir=media_dir,
        file_count=len(members),
        total_bytes=actual_total,
    )


def stage_directory_source(
    source_dir: Path | str,
    dest_dir: Path | str,
    *,
    max_entries: int = MAX_ARCHIVE_ENTRIES,
    max_member_bytes: int = MAX_MEMBER_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> StagedSource:
    """Safely validate and copy a local WhatsApp folder into `dest_dir`."""
    src_root = Path(source_dir)
    if src_root.is_symlink() or not src_root.is_dir():
        raise ValueError("source folder must be an existing non-symlink directory")
    root_resolved = src_root.resolve(strict=True)

    dest = Path(dest_dir)
    media_dir = dest / "media"
    dest.mkdir(parents=True, exist_ok=True)
    media_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve(strict=True)
    media_resolved = media_dir.resolve(strict=True)

    if dest_resolved == root_resolved or root_resolved in dest_resolved.parents:
        raise ValueError("staging directory must be outside source directory")

    files: list[tuple[Path, str]] = []
    seen_casefold: set[str] = set()
    total_size = 0

    for current, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        current_path = Path(current)
        if current_path.is_symlink():
            raise ValueError("symlink directory not permitted in source")
        for dname in dirnames:
            dpath = current_path / dname
            if dpath.is_symlink():
                raise ValueError("symlink directory not permitted in source")
        for fname in sorted(filenames, key=str.casefold):
            if len(files) >= max_entries:
                raise ValueError("source folder exceeds maximum entry count")
            fpath = current_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                raise ValueError("symlink or non-regular file not permitted in source")
            resolved_file = fpath.resolve(strict=True)
            try:
                resolved_file.relative_to(root_resolved)
            except ValueError as exc:
                raise ValueError("source file escapes root directory") from exc
            size = resolved_file.stat().st_size
            if size > max_member_bytes:
                raise ValueError("source file exceeds maximum size bound")
            total_size += size
            if total_size > max_total_bytes:
                raise ValueError("source folder exceeds total size bound")
            folded = fname.casefold()
            if folded in seen_casefold:
                raise ValueError(f"duplicate or casefold-colliding basename: {fname}")
            seen_casefold.add(folded)
            files.append((resolved_file, fname))

    if not files:
        raise ValueError("source folder contains no files")

    chat_name = _choose_chat_name([fname for _, fname in files])
    chat_path: Path | None = None
    actual_total = 0

    for src_file, fname in files:
        is_chat = fname == chat_name
        parent_dir = dest_resolved if is_chat else media_resolved
        target = (parent_dir / fname).resolve(strict=False)
        if target.parent != parent_dir:
            raise ValueError("resolved target escapes staging root")
        remaining = max_total_bytes - actual_total
        with src_file.open("rb") as src:
            written = _copy_bounded_stream(src, target, min(max_member_bytes, remaining))
        actual_total += written
        if is_chat:
            chat_path = target

    if chat_path is None:
        raise ValueError("WhatsApp chat export missing after staging")
    return StagedSource(
        chat_path=chat_path,
        media_dir=media_dir,
        file_count=len(files),
        total_bytes=actual_total,
    )


def stage_local_source(source: Path | str, dest_dir: Path | str, **bounds) -> StagedSource:
    """Stage a local `.zip` file or directory safely into `dest_dir`."""
    path = Path(source)
    if path.is_symlink():
        raise ValueError("symlink source path not permitted")
    if path.is_dir():
        return stage_directory_source(path, dest_dir, **bounds)
    if path.is_file() and path.suffix.lower() == ".zip":
        return stage_zip_source(path, dest_dir, **bounds)
    raise ValueError("source must be a local .zip archive or directory")
