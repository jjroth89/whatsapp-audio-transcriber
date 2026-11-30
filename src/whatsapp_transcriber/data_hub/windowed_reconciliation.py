"""Experimental, text-only reconciliation using the released WhatsApp parser.

Minute buckets bound alignment work without dropping historical records.
Matches are candidate observations, not authoritative message identities.
Only source text, metadata and locally computed attachment hashes enter here.
"""
from dataclasses import dataclass
from datetime import datetime
from collections import defaultdict
import re

from whatsapp_transcriber.parser import parse_chat_log
from whatsapp_transcriber.data_hub.reconciliation import propose

MAX_WINDOW = 1000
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


def _validate_order(rows):
    for left, right in zip(rows, rows[1:]):
        if left.minute > right.minute or (
            left.precision == right.precision == "second" and left.timestamp > right.timestamp
        ):
            raise ValueError("source order is not chronological; manual reconciliation required")


def parse_observations(text, attachment_hashes=None):
    """Project parsed messages; hashes keyed by one-based occurrence ordinal.

    Existing parser normalizations remain; this does not prove raw text fidelity.
    No path/file reads, binary retention, or automatic inference.
    """
    if not isinstance(text, str):
        raise TypeError("expected parsed-source text, never binary")
    hashes = dict(attachment_hashes or {})
    messages = parse_chat_log(text)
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
    _validate_order(rows)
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
