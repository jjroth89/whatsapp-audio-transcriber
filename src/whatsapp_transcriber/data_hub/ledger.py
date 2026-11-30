"""In-memory transaction/delta oracle; synthetic use only.

This is not a database, service, authorization implementation, or production
identity guarantee. Ordered matches/new records are a provisional acceptance
policy for the fixture. Ambiguous observations require explicit resolution.
"""
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json
import re
from threading import RLock
from uuid import UUID, uuid5

from whatsapp_transcriber.data_hub.windowed_reconciliation import Observation, PARSER_PROJECTION, propose_windowed
from whatsapp_transcriber.data_hub.native_extraction import normalize_key, normalize_result


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _key(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("invalid key")
    return value


def _revision(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid revision")
    return value


def _rows(observations):
    rows = tuple(observations)
    if not rows:
        raise ValueError("empty import")
    last_line = 0
    for ordinal, row in enumerate(rows, 1):
        if type(row) is not Observation:
            raise TypeError("expected text-only observations")
        if (type(row.ordinal) is not int or row.ordinal != ordinal
                or type(row.source_line) is not int or row.source_line <= last_line):
            raise ValueError("invalid observation provenance")
        last_line = row.source_line
        for name in ("raw_timestamp", "timestamp", "precision", "sender", "content"):
            if type(getattr(row, name)) is not str:
                raise TypeError("invalid text field")
        for name in ("is_system", "is_forwarded", "is_edited", "is_omitted_media"):
            if type(getattr(row, name)) is not bool:
                raise TypeError("invalid flag")
        for name in ("attachment_filename", "attachment_evidence", "attachment_type", "attachment_sha256"):
            v = getattr(row, name)
            if v is not None and type(v) is not str:
                raise TypeError("invalid attachment metadata")
        if row.attachment_sha256 and (not row.attachment_filename
                or not re.fullmatch("[0-9a-f]{64}", row.attachment_sha256)):
            raise ValueError("invalid attachment hash")
        if row.precision not in ("minute", "second") or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", row.timestamp):
            raise ValueError("invalid normalized timestamp")
    return rows


@dataclass(frozen=True)
class Message:
    message_id: str
    created_sequence: int
    versions: tuple

    @property
    def current(self):
        return self.versions[-1]


@dataclass(frozen=True)
class Conflict:
    conflict_id: str
    import_id: str
    observation: Observation
    candidate_versions: tuple


@dataclass(frozen=True)
class Event:
    sequence: int
    revision: int
    kind: str
    payload: str


@dataclass(frozen=True)
class Receipt:
    import_id: str
    base: int
    target: int
    new_ids: tuple
    matches: tuple
    conflict_ids: tuple
    accepted: tuple  # (source ordinal, canonical UUID, source revision)


@dataclass(frozen=True)
class Resolution:
    conflict_id: str
    action: str
    requested_message_id: str | None
    message_id: str
    target: int


@dataclass(frozen=True)
class Delta:
    base: int
    target: int
    body: str
    sha256: str
    events: tuple


@dataclass(frozen=True)
class _State:
    revision: int = 0
    messages: dict = field(default_factory=dict)
    imports: dict = field(default_factory=dict)
    keys: dict = field(default_factory=dict)
    receipts: dict = field(default_factory=dict)
    conflicts: dict = field(default_factory=dict)
    resolutions: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)
    events: tuple = ()
    checkpoints: dict = field(default_factory=dict)
    acknowledgments: dict = field(default_factory=dict)
    extraction_attempts: dict = field(default_factory=dict)  # immutable canonical JSON strings
    extraction_success: dict = field(default_factory=dict)
    extraction_links: frozenset = frozenset()
    enrichment_requests: dict = field(default_factory=dict)


def _ordered(messages):
    # Deterministic display order, not proof of chronology within coarse minute.
    return tuple(sorted(messages.values(), key=lambda m: (m.current.timestamp, m.created_sequence)))


def _emit(events, revision, kind, payload):
    events.append(Event(len(events) + 1, revision, kind, _json(payload)))


class Ledger:
    def __init__(self, conversation_id):
        self.conversation_id = str(UUID(conversation_id))
        self._namespace = UUID(self.conversation_id)
        self._state = _State()
        self._lock = RLock()

    @property
    def revision(self):
        return self._state.revision

    @property
    def import_count(self):
        return len(self._state.imports)

    @property
    def messages(self):
        return _ordered(self._state.messages)

    @property
    def pending_conflicts(self):
        s = self._state
        return tuple(c for k, c in s.conflicts.items() if k not in s.resolutions)

    def _id(self, kind, import_id, ordinal):
        return str(uuid5(self._namespace, f"{kind}:{import_id}:{ordinal}"))

    def commit_import(self, request_key, expected_base, observations):
        request_key = _key(request_key)
        expected_base = _revision(expected_base)
        rows = _rows(observations)
        payload = _json({"conversation_id": self.conversation_id,
                         "projection": PARSER_PROJECTION,
                         "observations": [asdict(row) for row in rows]})
        if len(payload.encode("utf-8")) > 16 * 1024 * 1024:
            raise ValueError("synthetic payload bound")
        digest = _digest(payload)
        with self._lock:
            s = self._state
            if request_key in s.keys and s.keys[request_key] != digest:
                raise ValueError("idempotency key reused for different observations")
            if digest in s.receipts:
                if request_key not in s.keys:
                    self._state = replace(s, keys={**s.keys, request_key: digest})
                return s.receipts[digest]
            if expected_base != s.revision:
                raise ValueError("stale base revision")
            prior = _ordered(s.messages)
            proposals = propose_windowed([m.current for m in prior], rows)
            target = s.revision + 1
            messages, conflicts, links = dict(s.messages), dict(s.conflicts), dict(s.links)
            events = list(s.events)
            new_ids, matches, conflict_ids, accepted = [], [], [], []
            for row, (kind, candidates) in zip(rows, proposals):
                if kind == "match":
                    mid = prior[candidates[0]].message_id
                    links[digest, row.ordinal] = mid
                    matches.append((row.ordinal, mid))
                    accepted.append((row.ordinal, mid, len(messages[mid].versions)))
                elif kind == "new":
                    mid = self._id("message", digest, row.ordinal)
                    messages[mid] = Message(mid, len(events) + 1, (row,))
                    links[digest, row.ordinal] = mid
                    new_ids.append(mid)
                    accepted.append((row.ordinal, mid, 1))
                    _emit(events, target, "new", {"message_id": mid,
                          "message_revision": 1, "import_id": digest, "observation": asdict(row)})
                elif kind == "conflict":
                    cid = self._id("conflict", digest, row.ordinal)
                    versions = tuple((prior[i].message_id, len(prior[i].versions)) for i in candidates)
                    conflict = Conflict(cid, digest, row, versions)
                    conflicts[cid] = conflict
                    conflict_ids.append(cid)
                    _emit(events, target, "conflict", asdict(conflict))
                else:
                    raise ValueError("unexpected proposal kind")
            receipt = Receipt(digest, s.revision, target, tuple(new_ids), tuple(matches), tuple(conflict_ids), tuple(accepted))
            # Publish one complete replacement only after all proposal processing succeeds.
            self._state = replace(s, revision=target, messages=messages,
                imports={**s.imports, digest: rows}, keys={**s.keys, request_key: digest},
                receipts={**s.receipts, digest: receipt}, conflicts=conflicts,
                links=links, events=tuple(events))
            return receipt

    def resolve(self, conflict_id, expected_base, action, message_id=None):
        """Explicit synthetic owner decision; caller authentication is external."""
        expected_base = _revision(expected_base)
        if action not in ("new", "link", "revise"):
            raise ValueError("invalid resolution action")
        with self._lock:
            s = self._state
            if conflict_id in s.resolutions:
                old = s.resolutions[conflict_id]
                if (old.action, old.requested_message_id) != (action, message_id):
                    raise ValueError("conflict already resolved differently")
                return old
            if expected_base != s.revision or conflict_id not in s.conflicts:
                raise ValueError("stale base or unknown conflict")
            c = s.conflicts[conflict_id]
            target = s.revision + 1
            messages, links, events = dict(s.messages), dict(s.links), list(s.events)
            payload = {"conflict_id": c.conflict_id, "import_id": c.import_id,
                       "observation": asdict(c.observation)}
            if action == "new":
                if message_id is not None:
                    raise ValueError("new resolution must not supply an existing identity")
                mid = self._id("message", c.import_id, c.observation.ordinal)
                messages[mid] = Message(mid, len(events) + 1, (c.observation,))
                payload["message_revision"] = 1
                kind = "new"
            else:
                candidates = dict(c.candidate_versions)
                if message_id not in candidates or message_id not in messages:
                    raise ValueError("resolution must select a recorded candidate")
                mid = message_id
                current = messages[mid]
                if len(current.versions) != candidates[mid]:
                    raise ValueError("candidate revision changed; fresh review required")
                if any(i == c.import_id and v == mid for (i, _), v in links.items()):
                    raise ValueError("candidate already linked to this import")
                if action == "link":
                    if current.current.alignment_key("link") != c.observation.alignment_key("link"):
                        raise ValueError("nonidentical observation requires explicit revision")
                    kind = "link"
                    payload["message_revision"] = len(current.versions)
                else:
                    kind = "revision"
                    messages[mid] = replace(current, versions=current.versions + (c.observation,))
                    payload["prior_message_revision"] = len(current.versions)
                    payload["message_revision"] = len(current.versions) + 1
            links[c.import_id, c.observation.ordinal] = mid
            payload["message_id"] = mid
            _emit(events, target, kind, payload)
            resolution = Resolution(conflict_id, action, message_id, mid, target)
            self._state = replace(s, revision=target, messages=messages, links=links,
                events=tuple(events), resolutions={**s.resolutions, conflict_id: resolution})
            return resolution

    @property
    def extraction_records(self):
        with self._lock:
            return tuple(json.loads(v) for _, v in sorted(self._state.extraction_attempts.items()))

    def cache_lookup(self, key_sha256):
        with self._lock:
            s = self._state
            aid = s.extraction_success.get(key_sha256)
            return {"hit": aid is not None,
                    "attempt": json.loads(s.extraction_attempts[aid]) if aid else None}

    def enrich(self, request_key, expected_base, message_id, message_revision,
               extraction_key, result=None, attempt_id=None):
        """Record a local extraction and/or link a compatible successful attempt.

        Attachment occurrence and extraction content identity remain independent.
        Never revise source text, auto-resolve conflicts, or replace a cached success.
        """
        request_key = _key(request_key)
        expected_base = _revision(expected_base)
        message_revision = _revision(message_revision)
        key = normalize_key(extraction_key)
        key_sha = _digest(_json(key))
        if key["scope"] != self.conversation_id or (result is None) == (attempt_id is None):
            raise ValueError("scope mismatch or missing/ambiguous extraction choice")
        if result is not None:
            result = normalize_result(key["kind"], result)
        signature = _digest(_json({"message_id": message_id, "message_revision": message_revision,
                                   "key": key, "result": result, "attempt_id": attempt_id}))
        with self._lock:
            s = self._state
            prior = s.enrichment_requests.get(request_key)
            if prior:
                if prior[0] != signature:
                    raise ValueError("enrichment request key reused")
                return json.loads(prior[1])
            if expected_base != s.revision:
                raise ValueError("stale base revision")
            msg = s.messages.get(message_id)
            if msg is None or message_revision != len(msg.versions):
                raise ValueError("unknown message or stale source revision")
            obs = msg.current
            if obs.attachment_sha256 != key["content_sha256"]:
                raise ValueError("extraction does not match occurrence bytes")
            if (key["kind"] == "stt" and obs.attachment_type != "audio") or (
                    key["kind"] == "ocr" and obs.attachment_type not in ("document", "image")):
                raise ValueError("incompatible attachment kind")
            attempts, successes = dict(s.extraction_attempts), dict(s.extraction_success)
            existing = successes.get(key_sha)
            if attempt_id is not None:
                if attempt_id != existing or attempt_id not in attempts:
                    raise ValueError("cache attempt is not the compatible successful result")
                aid = attempt_id
            elif existing is not None:
                record = json.loads(attempts[existing])
                if record["result"] != result:
                    raise ValueError("successful extraction is immutable; change processing key")
                aid = existing
            else:
                aid = str(uuid5(self._namespace, "extraction:" + request_key + ":" + key_sha))
                record = {"attempt_id": aid, "key_sha256": key_sha, "key": key, "result": result}
                attempts[aid] = _json(record)
                if result["status"] == "success":
                    successes[key_sha] = aid
            record = json.loads(attempts[aid])
            link = (message_id, message_revision, aid)
            linked = link not in s.extraction_links
            target = s.revision + int(linked)
            events = list(s.events)
            if linked:
                _emit(events, target, "enrichment", {"message_id": message_id,
                    "message_revision": message_revision, "attempt_id": aid,
                    "key_sha256": key_sha, "attachment_sha256": obs.attachment_sha256,
                    "attachment_filename": obs.attachment_filename,
                    "status": record["result"]["status"]})
            receipt = {"message_id": message_id, "message_revision": message_revision,
                       "attempt_id": aid, "key_sha256": key_sha, "status": record["result"]["status"],
                       "target": target, "linked": linked}
            self._state = replace(s, revision=target, events=tuple(events),
                extraction_attempts=attempts, extraction_success=successes,
                extraction_links=s.extraction_links | {link},
                enrichment_requests={**s.enrichment_requests, request_key: (signature, _json(receipt))})
            return receipt

    def delta(self, base, target=None):
        base = _revision(base)
        with self._lock:
            s = self._state
            target = s.revision if target is None else _revision(target)
            if not base <= target <= s.revision:
                raise ValueError("invalid delta range")
            events = tuple(e for e in s.events if base < e.revision <= target)
            referenced = sorted({json.loads(e.payload)["attempt_id"] for e in events if e.kind == "enrichment"})
            body = _json({"schema": "synthetic-delta-r2", "conversation_id": self.conversation_id,
                "base_revision": base, "target_revision": target,
                "events": [{"sequence": e.sequence, "revision": e.revision, "kind": e.kind,
                            "payload": json.loads(e.payload)} for e in events],
                "extractions": [json.loads(s.extraction_attempts[aid]) for aid in referenced]})
            return Delta(base, target, body, _digest(body), events)

    def checkpoint(self, consumer):
        return self._state.checkpoints.get(_key(consumer), 0)

    def ack(self, consumer, base, target, digest):
        consumer = _key(consumer)
        base, target = _revision(base), _revision(target)
        with self._lock:
            s = self._state
            delta = self.delta(base, target)
            if base == target or delta.sha256 != digest:
                raise ValueError("invalid acknowledgment digest or empty revision range")
            key = (consumer, base, target)
            current = s.checkpoints.get(consumer, 0)
            if s.acknowledgments.get(key) == digest:
                return current
            if base != current:
                raise ValueError("noncontiguous or stale acknowledgment")
            self._state = replace(s, checkpoints={**s.checkpoints, consumer: target},
                acknowledgments={**s.acknowledgments, key: digest})
            return target
