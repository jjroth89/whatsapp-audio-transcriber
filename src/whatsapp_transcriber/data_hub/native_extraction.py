"""Strict text-only projection of the existing local STT/OCR result contracts.

Retain native word/segment/page fields. Never accept paths, files, opaque binary
fields or arbitrary metadata. No attempt is called successful just because a
worker returned a dictionary.
"""
from dataclasses import asdict, fields
from hashlib import sha256
import json
import math
import re

from whatsapp_transcriber.data_hub.extraction_cache import ExtractionKey, _validate_key

MAX_RESULT_BYTES = 8 * 1024 * 1024


def _json(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(x):
    return sha256(_json(x).encode("utf-8")).hexdigest()


def _shape(x, required, optional=()):
    if type(x) is not dict or not set(required) <= x.keys() or x.keys() - set(required) - set(optional):
        raise ValueError("unexpected extraction fields")


def _text(x):
    if type(x) is not str or "\x00" in x:
        raise ValueError("invalid extraction text")
    return x


def _label(x):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", _text(x)):
        raise ValueError("invalid extraction label")


def _number(x, nullable=False):
    if nullable and x is None:
        return
    if type(x) not in (int, float) or not math.isfinite(x):
        raise ValueError("invalid numeric metadata")


def normalize_key(value):
    _shape(value, [f.name for f in fields(ExtractionKey)])
    key = ExtractionKey(**value)
    _validate_key(key)
    # Prevent accidental local path disclosure in identity metadata.
    for name in ("engine", "engine_version", "model", "language"):
        v = _text(getattr(key, name))
        if len(v) > 512 or "\\" in v or v.startswith("/") or re.match(r"^[A-Za-z]:", v):
            raise ValueError("path-like or oversized extraction key")
    return asdict(key)


def normalize_native(kind, data):
    """Derive success/partial/failure from actual native result fields."""
    if kind not in ("stt", "ocr"):
        raise ValueError("unsupported extraction kind")
    if type(data) is dict and set(data) == {"error"}:
        _label(data["error"])
        status = "failed"
    elif kind == "stt":
        _shape(data, ("text", "duration", "language", "confidence", "segments", "alerts", "engine"))
        _text(data["text"])
        _text(data["language"])
        _text(data["engine"])
        _number(data["duration"])
        _number(data["confidence"], True)
        if type(data["segments"]) is not list or type(data["alerts"]) is not list:
            raise ValueError("invalid STT arrays")
        for alert in data["alerts"]:
            _label(alert)
        for segment in data["segments"]:
            _shape(segment, ("start","end","text","avg_logprob","no_speech_prob","words"))
            _text(segment["text"])
            for field in ("start","end","avg_logprob","no_speech_prob"):
                _number(segment[field], True)
            if type(segment["words"]) is not list:
                raise ValueError("invalid word array")
            for word in segment["words"]:
                _shape(word, ("start","end","word","probability"))
                _text(word["word"])
                for field in ("start","end","probability"):
                    _number(word[field], True)
        failed = set(data["alerts"]) & {"no_audio_track","inaudible_or_silent","processing_failed"}
        status = "success" if data["text"].strip() and not failed else "failed"
    else:
        _shape(data, ("status","method","text","pages"), ("truncated","error"))
        if data["status"] not in ("failed","extracted","no_text_detected"):
            raise ValueError("invalid OCR status")
        _label(data["method"])
        _text(data["text"])
        if "truncated" in data and type(data["truncated"]) is not bool:
            raise ValueError("invalid truncation flag")
        if "error" in data:
            _label(data["error"])
        if type(data["pages"]) is not list:
            raise ValueError("invalid pages")
        last = 0
        for page in data["pages"]:
            _shape(page, ("page","method","text","status"), ("confidence","error"))
            if type(page["page"]) is not int or page["page"] <= last:
                raise ValueError("invalid page order")
            last = page["page"]
            _label(page["method"])
            _text(page["text"])
            if page["status"] not in ("extracted","failed","no_text_detected"):
                raise ValueError("invalid page status")
            if "confidence" in page:
                _number(page["confidence"], True)
            if "error" in page:
                _label(page["error"])
        any_text = bool(data["text"].strip() or any(p["text"].strip() for p in data["pages"]))
        fully = bool(data["pages"]) and all(p["status"] == "extracted" for p in data["pages"])
        status = "success" if data["status"] == "extracted" and any_text and fully else ("partial" if any_text else "failed")
    value = {"status": status, "payload": data}
    body = _json(value)
    if len(body.encode("utf-8")) > MAX_RESULT_BYTES:
        raise ValueError("extraction result too large")
    return json.loads(body)


def normalize_result(kind, value):
    _shape(value, ("status", "payload"))
    actual = normalize_native(kind, value["payload"])
    if actual["status"] != value["status"]:
        raise ValueError("extraction status does not match native result")
    return actual
