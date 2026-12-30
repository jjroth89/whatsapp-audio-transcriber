"""Experimental, text-only reconciliation using the released WhatsApp parser.

Minute buckets bound alignment work without dropping historical records.
Matches are candidate observations, not authoritative message identities.
Only source text, metadata and locally computed attachment hashes enter here.
"""
from dataclasses import dataclass, replace
from datetime import datetime
from collections import defaultdict
import re

from whatsapp_transcriber.parser import (
    detect_date_order,
    is_recognized_system_event,
    parse_chat_log,
)
from whatsapp_transcriber.data_hub.reconciliation import propose

MAX_WINDOW = 1000
MAX_SYSTEM_EVENT_INVERSION_SECONDS = 30 * 60
PARSER_PROJECTION = "wat-parser-1.4.0/windowed-r1"


@dataclass(frozen=True)
class Observation:
    ordinal: int
    source_line: int
    raw_timestamp: str
    timestamp: str
    precision: str
    sender: str
    content: str
    is_system: bool
    is_forwarded: bool
    is_edited: bool
    is_omitted_media: bool
    attachment_filename: str | None
    attachment_evidence: str | None
    attachment_type: str | None
    attachment_sha256: str | None

    @property
    def minute(self):
        return self.timestamp[:16]

    def alignment_key(self, side):
        # Missing local hash cannot prove two filename occurrences are identical.
        digest = self.attachment_sha256
        if self.attachment_filename and digest is None:
            digest = ("unverified", side, self.ordinal)
        return (self.minute, self.sender, (
            self.timestamp, self.precision, self.content, self.is_system,
            self.is_forwarded, self.is_edited, self.is_omitted_media,
            self.attachment_filename, self.attachment_evidence,
            self.attachment_type, digest))


def _timestamp(message):
    time = message.time_str.upper()
    precision = "second" if time.count(":") == 2 else "minute"
    pattern = "%I" if time.endswith(("AM", "PM")) else "%H"
    pattern += ":%M" + (":%S" if precision == "second" else "")
    if time.endswith(("AM", "PM")):
        time = time[:-2].strip() + " " + time[-2:]
        pattern += " %p"
    value = datetime.strptime(message.date_iso + " " + time, "%Y-%m-%d " + pattern)
    return value.isoformat(sep=" ", timespec="seconds"), precision


def _is_inverted(left, right):
    return left.minute > right.minute or (
        left.precision == right.precision == "second" and left.timestamp > right.timestamp
    )


def _validate_order(rows):
    for left, right in zip(rows, rows[1:]):
        if _is_inverted(left, right):
            raise ValueError("source order is not chronological; manual reconciliation required")


def _normalize_bounded_system_inversions(rows, max_inversion_seconds=MAX_SYSTEM_EVENT_INVERSION_SECONDS):
    """Accommodate bounded bidirectional timestamp inversions on recognized WhatsApp system events.

    Handles both:
      - backward clamp: left is a recognized system event stamped up to
        `max_inversion_seconds` later than right -> clamp left down to right.
      - forward clamp: right is a recognized system event stamped up to
        `max_inversion_seconds` earlier than left -> clamp right up to left.

    Preserves original ordinals, source_line numbers, raw_timestamp values, and
    already-associated attachment SHA-256 hashes. Genuine user-message inversions
    (including masked ones like user(10:15) -> sys(10:10) -> user(10:05)),
    unrecognized system text, and out-of-window anomalies remain untouched so
    _validate_order rejects them cleanly.
    """
    if type(max_inversion_seconds) is not int or max_inversion_seconds < 0:
        raise ValueError("invalid max system event inversion window")
    normalized = list(rows)
    applied = []
    clamped_indices = set()

    # Pass 1 (backward): clamp a late recognized system event down to its follower.
    for idx in range(len(normalized) - 2, -1, -1):
        left = normalized[idx]
        right = normalized[idx + 1]
        if not _is_inverted(left, right):
            continue
        if not (left.is_system and is_recognized_system_event(left.content)):
            continue
        left_dt = datetime.strptime(left.timestamp, "%Y-%m-%d %H:%M:%S")
        right_dt = datetime.strptime(right.timestamp, "%Y-%m-%d %H:%M:%S")
        delta_seconds = int((left_dt - right_dt).total_seconds())
        if not (0 < delta_seconds <= max_inversion_seconds):
            continue
        clamped = (right.minute + ":00") if left.precision == "minute" else right.timestamp
        normalized[idx] = replace(left, timestamp=clamped)
        clamped_indices.add(idx)
        applied.append({
            "ordinal": left.ordinal,
            "source_line": left.source_line,
            "raw_timestamp": left.raw_timestamp,
            "original_timestamp": left.timestamp,
            "normalized_timestamp": clamped,
            "delta_seconds": delta_seconds,
            "direction": "backward",
            "reason": "bounded_system_event_inversion",
        })

    # Pass 2 (forward): clamp an early recognized system event up to its predecessor.
    for idx in range(len(normalized) - 1):
        left = normalized[idx]
        right = normalized[idx + 1]
        if not _is_inverted(left, right):
            continue
        if (idx + 1) in clamped_indices:
            continue
        if not (right.is_system and is_recognized_system_event(right.content)):
            continue
        left_dt = datetime.strptime(left.timestamp, "%Y-%m-%d %H:%M:%S")
        right_dt = datetime.strptime(right.timestamp, "%Y-%m-%d %H:%M:%S")
        delta_seconds = int((left_dt - right_dt).total_seconds())
        if not (0 < delta_seconds <= max_inversion_seconds):
            continue
        clamped = (left.minute + ":00") if right.precision == "minute" else left.timestamp
        normalized[idx + 1] = replace(right, timestamp=clamped)
        clamped_indices.add(idx + 1)
        applied.append({
            "ordinal": right.ordinal,
            "source_line": right.source_line,
            "raw_timestamp": right.raw_timestamp,
            "original_timestamp": right.timestamp,
            "normalized_timestamp": clamped,
            "delta_seconds": delta_seconds,
            "direction": "forward",
            "reason": "bounded_system_event_inversion",
        })

    applied.sort(key=lambda entry: entry["ordinal"])
    return normalized, applied


def parse_observations_with_metadata(
    text,
    attachment_hashes=None,
    *,
    date_order=None,
    max_system_event_inversion_seconds=MAX_SYSTEM_EVENT_INVERSION_SECONDS,
):
    """Project parsed messages and return (observations, reconciliation_metadata).

    Attachment hashes (keyed by original 1-based ordinal) are associated BEFORE
    any bounded system-event timestamp normalization.
    """
    if not isinstance(text, str):
        raise TypeError("expected parsed-source text, never binary")
    hashes = dict(attachment_hashes or {})
    resolved_date_order = detect_date_order(text, date_order=date_order)
    messages = parse_chat_log(text, date_order=resolved_date_order)
    if text.strip() and not messages:
        raise ValueError("no parseable messages")
    if messages and any(line.strip() for line in text.splitlines()[:messages[0].line_number-1]):
        raise ValueError("unparsed leading content")
    rows = []
    for ordinal, m in enumerate(messages, 1):
        stamp, precision = _timestamp(m)
        digest = hashes.pop(ordinal, None)
        if digest is not None and (
            not m.attachment_filename or not isinstance(digest, str)
            or not re.fullmatch("[0-9a-fA-F]{64}", digest)
        ):
            raise ValueError("invalid occurrence attachment hash")
        rows.append(Observation(ordinal, m.line_number, m.raw_timestamp,
            stamp, precision, m.sender, m.content, m.is_system, m.is_forwarded,
            m.is_edited, m.is_omitted_media, m.attachment_filename,
            m.attachment_evidence, m.attachment_type, digest.lower() if digest else None))
    if hashes:
        raise ValueError("attachment hash refers to nonexistent occurrence")
    rows, normalizations = _normalize_bounded_system_inversions(
        rows, max_inversion_seconds=max_system_event_inversion_seconds
    )
    _validate_order(rows)
    metadata = {
        "date_order": resolved_date_order,
        "system_event_normalizations": normalizations,
    }
    return rows, metadata


def parse_observations(
    text,
    attachment_hashes=None,
    *,
    date_order=None,
    max_system_event_inversion_seconds=MAX_SYSTEM_EVENT_INVERSION_SECONDS,
):
    """Project parsed messages; hashes keyed by one-based occurrence ordinal.

    Existing parser normalizations remain; this does not prove raw text fidelity.
    No path/file reads, binary retention, or automatic inference.
    """
    rows, _ = parse_observations_with_metadata(
        text,
        attachment_hashes=attachment_hashes,
        date_order=date_order,
        max_system_event_inversion_seconds=max_system_event_inversion_seconds,
    )
    return rows


def propose_windowed(previous, incoming):
    """Return match/new/conflict proposals with zero-based prior indices.

    Minute partitions preserve local ambiguity and bound quadratic work.
    Unanchored historical insertions remain conflicts; no deletion inference.
    """
    _validate_order(previous)
    _validate_order(incoming)
    old_windows, new_windows = defaultdict(list), defaultdict(list)
    for i, row in enumerate(previous):
        old_windows[row.minute].append((i, row))
    for i, row in enumerate(incoming):
        new_windows[row.minute].append((i, row))
    if any(len(w) > MAX_WINDOW for windows in (old_windows, new_windows) for w in windows.values()):
        raise ValueError("dense timestamp window exceeds synthetic bound")
    result = [None] * len(incoming)
    for minute, current in new_windows.items():
        old = old_windows.get(minute, [])
        local = propose([row.alignment_key("old") for _, row in old],
                        [row.alignment_key("new") for _, row in current])
        for (i, _), (kind, candidates) in zip(current, local):
            result[i] = (kind, tuple(old[k][0] for k in candidates))
    anchors = [i for i, (kind, _) in enumerate(result) if kind == "match"]
    for i, (kind, candidates) in enumerate(result):
        if kind == "match" or candidates:
            continue
        if not previous or incoming[i].minute > previous[-1].minute:
            result[i] = ("new", ())
        elif anchors and anchors[0] < i < anchors[-1]:
            result[i] = ("new", ())
        else:
            result[i] = ("conflict", ())
    return result
