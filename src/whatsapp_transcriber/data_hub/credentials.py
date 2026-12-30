"""Native Windows DPAPI credential loader and persistent state directory helpers.

Uses only Python stdlib modules (`ctypes` -> `Crypt32.dll` / `Kernel32.dll` on
Windows) so minimal reader installs (`pip install --no-deps`) work without any
extra dependencies. Falls back cleanly to environment variables on POSIX/CI.
Never prints, logs, or echoes decrypted credential values.
"""
from __future__ import annotations

import base64
import binascii
import ctypes
import json
import os
import re
import sys
from pathlib import Path

from whatsapp_transcriber.data_hub.archive_extract import is_symlink_or_reparse
from whatsapp_transcriber.data_hub.client import Client
from whatsapp_transcriber.data_hub.postgres_journal import canonical

ALLOWED_CREDENTIAL_KEYS = frozenset(
    {
        "MAS_DATA_HUB_URL",
        "MAS_DATA_HUB_TOKEN",
        "MAS_DATA_HUB_CF_ACCESS_CLIENT_ID",
        "MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET",
    }
)
DEFAULT_CREDENTIALS_FILENAME = "credentials.dpapi"
CRYPTPROTECT_UI_FORBIDDEN = 0x1
MAX_CREDENTIALS_BYTES = 1024 * 1024

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def default_state_dir() -> Path:
    """Return the persistent per-user config/state directory for `wat-sync`."""
    override = os.environ.get("WAT_SYNC_STATE_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "wat-sync"
        return Path.home() / "AppData" / "Local" / "wat-sync"
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config:
        return Path(xdg_config) / "wat-sync"
    return Path.home() / ".config" / "wat-sync"


def resolve_state_dir(state_dir: Path | None = None) -> Path:
    """Resolve and validate the persistent state directory (no symlinks/reparse points)."""
    base = Path(state_dir) if state_dir is not None else default_state_dir()
    if os.path.lexists(base) and is_symlink_or_reparse(base):
        raise ValueError("state directory symlink or reparse point not permitted")
    return base


def _windows_dpapi_apis():
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    return DATA_BLOB, crypt32, kernel32


def dpapi_protect(plaintext: bytes, *, description: str = "wat-sync") -> bytes:
    """Encrypt bytes using the current Windows user's DPAPI scope."""
    if sys.platform != "win32":
        raise RuntimeError("DPAPI credential protection is only available on Windows")
    if not isinstance(plaintext, (bytes, bytearray)):
        raise TypeError("plaintext must be bytes")
    data = bytes(plaintext)
    DATA_BLOB, crypt32, kernel32 = _windows_dpapi_apis()
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        description,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError("Windows DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def dpapi_unprotect(blob: bytes) -> bytes:
    """Decrypt bytes using the current Windows user's DPAPI scope."""
    if sys.platform != "win32":
        raise RuntimeError("DPAPI credential decryption is only available on Windows")
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        raise ValueError("DPAPI blob must be non-empty bytes")
    data = bytes(blob)
    DATA_BLOB, crypt32, kernel32 = _windows_dpapi_apis()
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def validate_credentials_payload(data: dict) -> dict[str, str]:
    """Validate allowed credential keys and verify Client security invariants."""
    if type(data) is not dict:
        raise ValueError("credentials payload must be a JSON object")
    extra = set(data.keys()) - ALLOWED_CREDENTIAL_KEYS
    if extra:
        raise ValueError("unknown credential field in payload")
    cleaned: dict[str, str] = {}
    for k, v in data.items():
        if v is None:
            continue
        if type(v) is not str or not v or "\n" in v or "\r" in v:
            raise ValueError(f"invalid credential value for {k}")
        cleaned[k] = v
    if "MAS_DATA_HUB_URL" not in cleaned or "MAS_DATA_HUB_TOKEN" not in cleaned:
        raise ValueError("MAS_DATA_HUB_URL and MAS_DATA_HUB_TOKEN are required")
    # Reuse Client constructor checks (HTTPS/loopback rule, paired CF Access headers, etc.).
    Client(
        cleaned["MAS_DATA_HUB_URL"],
        cleaned["MAS_DATA_HUB_TOKEN"],
        access_client_id=cleaned.get("MAS_DATA_HUB_CF_ACCESS_CLIENT_ID"),
        access_client_secret=cleaned.get("MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET"),
    )
    return cleaned


def _decode_blob_file(raw: bytes) -> bytes:
    """Decode raw DPAPI bytes, hex-encoded text (ConvertFrom-SecureString), or dpapi-b64."""
    if not raw or len(raw) > MAX_CREDENTIALS_BYTES:
        raise ValueError("credentials file is empty or exceeds bound")
    text_candidate: str | None = None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text_candidate = raw.decode("utf-16").strip()
        except UnicodeDecodeError:
            text_candidate = None
    elif raw.startswith(b"dpapi-b64:") or all(b in b"0123456789abcdefABCDEF \t\r\n" for b in raw[: min(len(raw), 64)]):
        try:
            text_candidate = raw.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            text_candidate = None

    if text_candidate is not None:
        if text_candidate.startswith("dpapi-b64:"):
            b64_part = text_candidate[len("dpapi-b64:") :].strip()
            try:
                return base64.b64decode(b64_part, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("invalid base64 DPAPI credentials blob") from None
        stripped = "".join(text_candidate.split())
        if stripped and len(stripped) % 2 == 0 and _HEX_RE.fullmatch(stripped):
            return bytes.fromhex(stripped)
    return raw


def _decode_plaintext_json(decrypted: bytes) -> dict:
    """Decode decrypted credential JSON from UTF-8 (with optional BOM) or UTF-16LE."""
    if not decrypted:
        raise ValueError("decrypted credentials payload is empty")
    text: str | None = None
    # Detect UTF-16LE (common with PowerShell SecureString).
    if decrypted.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = decrypted.decode("utf-16")
    elif len(decrypted) >= 2 and len(decrypted) % 2 == 0 and b"\x00" in decrypted[:8]:
        try:
            text = decrypted.decode("utf-16-le")
        except UnicodeDecodeError:
            text = None
    if text is None:
        try:
            text = decrypted.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("decrypted credentials payload is not valid UTF-8/UTF-16 JSON") from None
    try:
        parsed = json.loads(text)
    except ValueError:
        raise ValueError("decrypted credentials payload is not valid JSON") from None
    if type(parsed) is not dict:
        raise ValueError("decrypted credentials payload must be a JSON object")
    return parsed


def load_dpapi_credentials(path: Path | str) -> dict[str, str]:
    """Load, decrypt, and validate a DPAPI-protected JSON credentials file."""
    cred_path = Path(path)
    if os.path.lexists(cred_path) and is_symlink_or_reparse(cred_path):
        raise ValueError("credentials file symlink or reparse point not permitted")
    if not cred_path.is_file():
        raise ValueError("credentials file not found")
    raw = cred_path.read_bytes()
    blob = _decode_blob_file(raw)
    decrypted = dpapi_unprotect(blob)
    parsed = _decode_plaintext_json(decrypted)
    return validate_credentials_payload(parsed)


def store_dpapi_credentials(path: Path | str, payload: dict[str, str]) -> dict:
    """Validate, encrypt with Windows DPAPI, and atomically store credentials JSON."""
    validated = validate_credentials_payload(payload)
    cred_path = Path(path)
    if os.path.lexists(cred_path.parent) and is_symlink_or_reparse(cred_path.parent):
        raise ValueError("credentials directory symlink or reparse point not permitted")
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(cred_path) and is_symlink_or_reparse(cred_path):
        raise ValueError("credentials file symlink or reparse point not permitted")
    encrypted = dpapi_protect(canonical(validated).encode("utf-8"))
    tmp = cred_path.with_suffix(cred_path.suffix + ".tmp")
    if os.path.lexists(tmp) and is_symlink_or_reparse(tmp):
        raise ValueError("temporary credentials file symlink or reparse point not permitted")
    tmp.write_bytes(encrypted)
    os.replace(tmp, cred_path)
    return {
        "stored": True,
        "has_access_credentials": "MAS_DATA_HUB_CF_ACCESS_CLIENT_ID" in validated,
        "keys": sorted(validated.keys()),
    }


def _client_from_mapping(creds: dict[str, str]) -> Client:
    return Client(
        creds["MAS_DATA_HUB_URL"],
        creds["MAS_DATA_HUB_TOKEN"],
        access_client_id=creds.get("MAS_DATA_HUB_CF_ACCESS_CLIENT_ID"),
        access_client_secret=creds.get("MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET"),
    )


def client_from_credentials(
    credentials_file: Path | str | None = None,
    *,
    state_dir: Path | None = None,
) -> Client:
    """Build a Client using explicit DPAPI file, env vars, default Windows DPAPI file, or env fallback."""
    explicit = credentials_file or os.environ.get("WAT_SYNC_DPAPI_FILE")
    if explicit:
        return _client_from_mapping(load_dpapi_credentials(Path(explicit)))
    if os.environ.get("MAS_DATA_HUB_URL") and os.environ.get("MAS_DATA_HUB_TOKEN"):
        return Client.from_env()
    if sys.platform == "win32":
        default_file = resolve_state_dir(state_dir) / DEFAULT_CREDENTIALS_FILENAME
        if os.path.lexists(default_file) and is_symlink_or_reparse(default_file):
            raise ValueError("credentials file symlink or reparse point not permitted")
        if default_file.is_file():
            return _client_from_mapping(load_dpapi_credentials(default_file))
    return Client.from_env()
