"""Local synthetic extraction-cache contract, not a persistent service.

Only text results and typed metadata are retained. Worker closures run locally;
neither original bytes nor file paths are passed to the cache. A caller must
include all relevant versioned settings, prompt/vocabulary digests, and the
approved trust scope. This is not a production upload or security boundary.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from threading import RLock
from uuid import UUID


def _hash(value):
    if type(value) is not str or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("expected lowercase SHA-256 digest")
    return value


def _text(value):
    if type(value) is not str:
        raise TypeError("expected text only")
    return value


def _label(value):
    value = _text(value)
    if not value.strip():
        raise ValueError("empty metadata")
    return value


def _settings(value):
    if type(value) is dict:
        if any(type(k) is not str for k in value):
            raise TypeError("settings keys must be strings")
        for item in value.values():
            _settings(item)
    elif type(value) is list:
        for item in value:
            _settings(item)
    elif value is not None and type(value) not in (str, bool, int, float):
        raise TypeError("settings must be JSON data, not binary")
    return value


@dataclass(frozen=True)
class ExtractionKey:
    scope: str
    content_sha256: str
    kind: str
    engine: str
    engine_version: str
    model: str
    language: str
    settings_sha256: str

    @classmethod
    def make(cls, scope, content_sha256, kind, engine, engine_version,
             model, language, settings):
        if type(settings) is not dict:
            raise TypeError("expected settings object")
        body = json.dumps(_settings(settings), sort_keys=True,
                          separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        key = cls(str(UUID(scope)), _hash(content_sha256), kind, engine,
                  engine_version, model, language, sha256(body.encode("utf-8")).hexdigest())
        _validate_key(key)
        return key


def _validate_key(key):
    if type(key) is not ExtractionKey:
        raise TypeError("expected typed extraction key")
    if str(UUID(key.scope)) != key.scope or key.kind not in ("stt", "ocr"):
        raise ValueError("invalid scope or extraction kind")
    _hash(key.content_sha256)
    _hash(key.settings_sha256)
    for name in ("engine", "engine_version", "model", "language"):
        _label(getattr(key, name))


@dataclass(frozen=True)
class Page:
    number: int
    status: str
    text: str
    method: str


@dataclass(frozen=True)
class ExtractionResult:
    status: str
    text: str
    pages: tuple = ()


def _validate_result(result):
    if type(result) is not ExtractionResult or type(result.pages) is not tuple:
        raise TypeError("expected immutable extraction result")
    _text(result.text)
    if result.status not in ("success", "partial", "failed"):
        raise ValueError("invalid result status")
    prior = 0
    for page in result.pages:
        if type(page) is not Page or type(page.number) is not int or page.number <= prior:
            raise ValueError("page numbers must be strictly increasing")
        prior = page.number
        _text(page.text)
        _label(page.method)
        if page.status not in ("extracted", "failed", "no_text_detected"):
            raise ValueError("invalid page status")
    if result.status == "success":
        if any(page.status != "extracted" for page in result.pages):
            raise ValueError("partial pages cannot be marked fully successful")
        if not (result.text.strip() or any(page.text.strip() for page in result.pages)):
            raise ValueError("empty extraction cannot be reused as verified text")


class ExtractionCache:
    def __init__(self, scope):
        self.scope = str(UUID(scope))
        self._history = {}
        self._lock = RLock()

    def _check(self, key):
        _validate_key(key)
        if key.scope != self.scope:
            raise ValueError("cross-scope extraction reuse prohibited")

    @property
    def entry_count(self):
        with self._lock:
            return len(self._history)

    def history(self, key):
        self._check(key)
        with self._lock:
            return self._history.get(key, ())

    def get_or_compute(self, key, worker):
        """Synthetic local single-flight; never a remote compute endpoint."""
        self._check(key)
        with self._lock:
            attempts = self._history.get(key, ())
            if attempts and attempts[-1].status == "success":
                return attempts[-1], True
            result = worker()
            _validate_result(result)
            self._history[key] = attempts + (result,)
            return result, False
