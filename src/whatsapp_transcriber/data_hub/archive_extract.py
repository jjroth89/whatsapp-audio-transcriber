"""Hardened local-only ZIP archive and folder staging for `wat-sync`.

Rejects traversal, absolute paths, Windows drive letters, UNC paths, NUL/control
characters (including ZIP `orig_filename` NUL truncation), Windows reserved
device names, trailing dot/space aliases, symlinks/junctions/reparse points,
duplicate/casefold-colliding basenames, and zip-bomb size/entry bounds. Staged
outputs stay local; originals never leave the host. All exceptions use sanitized
constant messages without reflecting raw untrusted filenames.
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
_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True)
class StagedSource:
    """Result of local ZIP or folder staging."""

    chat_path: Path
    media_dir: Path
    file_count: int
    total_bytes: int


def is_symlink_or_reparse(path: Path) -> bool:
    """Return True if an existing path is a symlink, Windows junction, or reparse point."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
        if os.path.lexists(path):
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                return True
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & _REPARSE_ATTR:
                return True
    except OSError:
        return True
    return False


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
        raise ValueError("expected exactly one WhatsApp .txt chat export")
    return preferred[0]


def validate_member_path(
    raw_name: str,
    *,
    is_dir: bool = False,
    orig_name: str | None = None,
) -> str:
    """Validate an archive or relative entry path and return its safe basename."""
    if orig_name is not None:
        if not isinstance(orig_name, str) or "\x00" in orig_name or orig_name != raw_name:
            raise ValueError("null byte or truncated archive entry path not permitted")
    if not isinstance(raw_name, str) or not raw_name:
        raise ValueError("empty archive entry path")
    if "\x00" in raw_name or any(ord(ch) < 32 for ch in raw_name):
        raise ValueError("control character in entry path not permitted")
    if raw_name.startswith(("/", "\\")):
        raise ValueError("absolute entry path not permitted")
    if raw_name.startswith(("//", "\\\\")):
        raise ValueError("UNC entry path not permitted")
    if "\\" in raw_name:
        raise ValueError("backslash separator in entry path not permitted")
    if ":" in raw_name or re.match(r"^[A-Za-z]:", raw_name):
        raise ValueError("drive prefix or colon in entry path not permitted")

    stripped = raw_name.rstrip("/")
    if not stripped:
        raise ValueError("empty archive entry path")
    segments = stripped.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise ValueError("unsafe path traversal segment not permitted")
        if seg != seg.rstrip(" ."):
            raise ValueError("trailing dot or space path alias not permitted")
        stem = seg.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED:
            raise ValueError("reserved device filename not permitted")
    if is_dir:
        return ""
    return segments[-1]


def _copy_bounded_stream(src, dst_path: Path, max_bytes: int) -> int:
    if os.path.lexists(dst_path) or is_symlink_or_reparse(dst_path):
        raise ValueError("destination path collision or symlink not permitted")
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


def _prepare_staging_dirs(dest_dir: Path | str) -> tuple[Path, Path]:
    dest = Path(dest_dir)
    for anc in (dest, *dest.parents):
        if os.path.lexists(anc) and is_symlink_or_reparse(anc):
            # Allow only if system root itself is a known OS link above the leaf; reject direct/leaf symlinks.
            if anc == dest or anc == dest.parent:
                raise ValueError("destination directory symlink or reparse point not permitted")
    if os.path.lexists(dest) and is_symlink_or_reparse(dest):
        raise ValueError("destination directory symlink or reparse point not permitted")
    dest.mkdir(parents=True, exist_ok=True)
    if is_symlink_or_reparse(dest):
        raise ValueError("destination directory symlink or reparse point not permitted")

    media_dir = dest / "media"
    if os.path.lexists(media_dir) and is_symlink_or_reparse(media_dir):
        raise ValueError("destination media directory symlink or reparse point not permitted")
    media_dir.mkdir(parents=True, exist_ok=True)
    if is_symlink_or_reparse(media_dir):
        raise ValueError("destination media directory symlink or reparse point not permitted")

    return dest.resolve(strict=True), media_dir.resolve(strict=True)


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
    if is_symlink_or_reparse(zp) or not zp.is_file():
        raise ValueError("source ZIP must be a regular non-symlink local file")

    dest_resolved, media_resolved = _prepare_staging_dirs(dest_dir)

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
            orig_name = getattr(info, "orig_filename", info.filename)
            fname = validate_member_path(
                info.filename, is_dir=info.is_dir(), orig_name=orig_name
            )
            if info.is_dir():
                continue
            if info.file_size < 0 or info.file_size > max_member_bytes:
                raise ValueError("archive member exceeds maximum size bound")
            declared_total += info.file_size
            if declared_total > max_total_bytes:
                raise ValueError("archive exceeds total uncompressed size bound")
            folded = fname.casefold()
            if folded in seen_casefold:
                raise ValueError("duplicate or casefold-colliding archive basename")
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
            if is_symlink_or_reparse(parent_dir):
                raise ValueError("staging target directory symlink not permitted")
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
        media_dir=media_resolved,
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
    if is_symlink_or_reparse(src_root) or not src_root.is_dir():
        raise ValueError("source folder must be an existing non-symlink directory")
    root_resolved = src_root.resolve(strict=True)

    dest_resolved, media_resolved = _prepare_staging_dirs(dest_dir)
    if dest_resolved == root_resolved or root_resolved in dest_resolved.parents:
        raise ValueError("staging directory must be outside source directory")

    files: list[tuple[Path, str]] = []
    seen_casefold: set[str] = set()
    total_size = 0

    for current, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        current_path = Path(current)
        if is_symlink_or_reparse(current_path):
            raise ValueError("symlink or reparse point directory not permitted in source")
        for dname in dirnames:
            dpath = current_path / dname
            if is_symlink_or_reparse(dpath):
                raise ValueError("symlink or reparse point directory not permitted in source")
            validate_member_path(dname, is_dir=True)
        for fname in sorted(filenames, key=str.casefold):
            if len(files) >= max_entries:
                raise ValueError("source folder exceeds maximum entry count")
            fpath = current_path / fname
            if is_symlink_or_reparse(fpath) or not fpath.is_file():
                raise ValueError("symlink or non-regular file not permitted in source")
            validate_member_path(fname, is_dir=False)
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
                raise ValueError("duplicate or casefold-colliding source basename")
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
        if is_symlink_or_reparse(parent_dir):
            raise ValueError("staging target directory symlink not permitted")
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
        media_dir=media_resolved,
        file_count=len(files),
        total_bytes=actual_total,
    )


def stage_local_source(source: Path | str, dest_dir: Path | str, **bounds) -> StagedSource:
    """Stage a local ZIP archive (with or without `.zip` suffix) or directory safely into `dest_dir`."""
    path = Path(source)
    if is_symlink_or_reparse(path):
        raise ValueError("symlink or reparse point source path not permitted")
    if path.is_dir():
        return stage_directory_source(path, dest_dir, **bounds)
    if path.is_file() and (path.suffix.lower() == ".zip" or zipfile.is_zipfile(path)):
        return stage_zip_source(path, dest_dir, **bounds)
    raise ValueError("source must be a local .zip archive or directory")
