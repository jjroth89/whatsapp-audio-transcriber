"""Bounded PostgreSQL-backed transaction journal using the tested ledger oracle.

Experimental: replay is O(number of commands) on writes, capped explicitly.
Reads use the indexed committed event stream. No production deployment implied.
The journal is authoritative; every mutation and derived event is one DB transaction.
"""
import json
import re
from dataclasses import asdict, is_dataclass, fields
from hashlib import sha256
from uuid import UUID

from ledger_spike import Ledger
from windowed_reconciliation import Observation, PARSER_PROJECTION
from native_extraction import normalize_key, normalize_result

MAX_COMMANDS = 2000
MAX_JOURNAL_BYTES = 64 * 1024 * 1024
MAX_HISTORY_EVENTS = 100000
MAX_BODY = 16 * 1024 * 1024
MAX_DELTA_EVENTS = 20000


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode("utf-8")).hexdigest()


def scope_id(value):
    return str(UUID(value))


def revision(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid revision")
    return value


def key(value):
    if type(value) is not str or not value.strip() or len(value) > 256:
        raise ValueError("invalid key")
    return value


def hash_value(value):
    if type(value) is not str or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("invalid sha256")
    return value


def shape(value, names):
    if type(value) is not dict or set(value) != set(names):
        raise ValueError("invalid object fields")
    return value


def normalized_operation(op):
    if type(op) is not dict:
        raise ValueError("operation must be an object")
    kind = op.get("kind")
    if kind == "import":
        shape(op, ("kind", "request_key", "base", "source_sha256", "projection", "observations"))
        key(op["request_key"])
        revision(op["base"])
        hash_value(op["source_sha256"])
        if op["projection"] != PARSER_PROJECTION or type(op["observations"]) is not list:
            raise ValueError("unsupported projection")
        names = [f.name for f in fields(Observation)]
        for row in op["observations"]:
            shape(row, names)
    elif kind == "resolve":
        shape(op, ("kind", "conflict_id", "base", "action", "message_id"))
        scope_id(op["conflict_id"])
        revision(op["base"])
        if op["action"] not in ("new", "revise", "link"):
            raise ValueError("invalid action")
        if op["message_id"] is not None:
            scope_id(op["message_id"])
    elif kind == "enrich":
        shape(op, ("kind", "request_key", "base", "message_id", "message_revision", "extraction_key", "result", "attempt_id"))
        key(op["request_key"])
        revision(op["base"])
        scope_id(op["message_id"])
        revision(op["message_revision"])
        k = normalize_key(op["extraction_key"])
        if (op["result"] is None) == (op["attempt_id"] is None):
            raise ValueError("choose result or cached attempt")
        if op["result"] is not None:
            normalize_result(k["kind"], op["result"])
        else:
            scope_id(op["attempt_id"])
    elif kind == "ack":
        shape(op, ("kind", "consumer", "base", "target", "sha256"))
        key(op["consumer"])
        revision(op["base"])
        revision(op["target"])
        hash_value(op["sha256"])
    else:
        raise ValueError("unknown operation")
    body = canonical(op)
    if len(body.encode("utf-8")) > MAX_BODY:
        raise ValueError("operation too large")
    # Detach mutable caller data and reject non-JSON values.
    return json.loads(body)


def execute(ledger, op):
    kind = op["kind"]
    if kind == "import":
        # source_sha256 is a client claim; original export bytes never reach the store.
        result = ledger.commit_import(op["request_key"], op["base"],
                                      [Observation(**row) for row in op["observations"]])
    elif kind == "resolve":
        result = ledger.resolve(op["conflict_id"], op["base"], op["action"], op["message_id"])
    elif kind == "enrich":
        result = ledger.enrich(op["request_key"], op["base"], op["message_id"], op["message_revision"],
                               op["extraction_key"], op["result"], op["attempt_id"])
    else:
        result = ledger.ack(op["consumer"], op["base"], op["target"], op["sha256"])
    return json.loads(canonical(asdict(result) if is_dataclass(result) else result))


def delta_body(conversation_id, base, target, rows, extractions=()):
    body = canonical({"schema": "synthetic-delta-r2", "conversation_id": conversation_id,
        "base_revision": base, "target_revision": target,
        "events": [{"sequence": seq, "revision": rev, "kind": kind, "payload": payload}
                   for seq, rev, kind, payload in rows], "extractions": list(extractions)})
    return {"base": base, "target": target, "body": body,
            "sha256": sha256(body.encode("utf-8")).hexdigest()}


class PostgresJournal:
    def __init__(self, dsn, schema="wat_evidence"):
        if not re.fullmatch("[a-z][a-z0-9_]{0,62}", schema):
            raise ValueError("invalid trusted schema")
        self.dsn = dsn
        self.schema = schema

    def connect(self):
        # Optional service dependency, never imported by standalone transcriber.
        import psycopg
        from psycopg import sql
        conn = psycopg.connect(self.dsn, connect_timeout=5)
        try:
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(
                sql.Identifier(self.schema)))
            return conn
        except BaseException:
            conn.close()
            raise

    def _replay(self, conn, cid, expected_revision, expected_count, event_count):
        if expected_count > MAX_COMMANDS:
            raise RuntimeError("journal exceeds qualified replay bound")
        ledger = Ledger(cid)
        commands = conn.execute(
            "SELECT ordinal, digest, operation, receipt_sha256, receipt "
            "FROM wat_command WHERE conversation_id=%s ORDER BY ordinal", (cid,)).fetchall()
        if len(commands) != expected_count:
            raise RuntimeError("journal count mismatch")
        for ordinal, (stored_ordinal, stored_digest, op, receipt_hash, receipt) in enumerate(commands, 1):
            if stored_ordinal != ordinal or digest(op) != stored_digest:
                raise RuntimeError("journal integrity mismatch")
            result = execute(ledger, normalized_operation(op))
            if digest(result) != receipt_hash or result != receipt:
                raise RuntimeError("journal replay diverged")
        expected = ledger.delta(0).events
        stored = conn.execute("SELECT sequence, revision, kind, payload FROM wat_event "
            "WHERE conversation_id=%s ORDER BY sequence", (cid,)).fetchall()
        if ledger.revision != expected_revision or len(expected) != event_count:
            raise RuntimeError("journal state mismatch")
        if stored != [(e.sequence, e.revision, e.kind, json.loads(e.payload)) for e in expected]:
            raise RuntimeError("event projection diverged")
        extractions = conn.execute("SELECT record FROM wat_extraction WHERE conversation_id=%s ORDER BY attempt_id", (cid,)).fetchall()
        if [r[0] for r in extractions] != list(ledger.extraction_records):
            raise RuntimeError("extraction projection diverged")
        return ledger

    def apply(self, conversation_id, operation):
        cid = scope_id(conversation_id)
        op = normalized_operation(operation)
        d = digest(op)
        with self.connect() as conn:
            # No cross-conversation mutation; row lock serializes imports, resolutions, acks.
            conn.execute("INSERT INTO wat_conversation(id) VALUES (%s) ON CONFLICT DO NOTHING", (cid,))
            rev, count, seq, journal_bytes = conn.execute(
                "SELECT revision, command_count, event_count, journal_bytes FROM wat_conversation "
                "WHERE id=%s FOR UPDATE", (cid,)).fetchone()
            if journal_bytes > MAX_JOURNAL_BYTES or seq > MAX_HISTORY_EVENTS:
                raise RuntimeError("journal exceeds qualified resource bound")
            ledger = self._replay(conn, cid, rev, count, seq)
            old = conn.execute("SELECT receipt FROM wat_command WHERE conversation_id=%s AND digest=%s",
                               (cid, d)).fetchone()
            if old is not None:
                return old[0]
            size = len(canonical(op).encode("utf-8"))
            if count >= MAX_COMMANDS or journal_bytes + size > MAX_JOURNAL_BYTES:
                raise ValueError("journal capacity reached; migration required")
            prior_attempts = {r["attempt_id"] for r in ledger.extraction_records}
            result = execute(ledger, op)
            new_events = ledger.delta(rev).events
            if seq + len(new_events) > MAX_HISTORY_EVENTS:
                raise ValueError("event capacity reached; migration required")
            if new_events and new_events[0].sequence != seq + 1:
                raise RuntimeError("noncontiguous event sequence")
            for e in new_events:
                conn.execute("INSERT INTO wat_event(conversation_id,sequence,revision,kind,payload) "
                    "VALUES (%s,%s,%s,%s,%s::jsonb)", (cid, e.sequence, e.revision, e.kind, e.payload))
            for record in ledger.extraction_records:
                if record["attempt_id"] not in prior_attempts:
                    conn.execute("INSERT INTO wat_extraction(conversation_id,attempt_id,key_sha256,status,record) "
                        "VALUES (%s,%s,%s,%s,%s::jsonb)", (cid, record["attempt_id"], record["key_sha256"],
                        record["result"]["status"], canonical(record)))
            conn.execute("INSERT INTO wat_command(conversation_id,ordinal,digest,operation,receipt_sha256,receipt) "
                "VALUES (%s,%s,%s,%s::jsonb,%s,%s::jsonb)",
                (cid, count + 1, d, canonical(op), digest(result), canonical(result)))
            conn.execute("UPDATE wat_conversation SET revision=%s, command_count=%s, event_count=%s, journal_bytes=%s WHERE id=%s",
                (ledger.revision, count + 1, seq + len(new_events), journal_bytes + size, cid))
            return result

    def ready(self):
        with self.connect() as conn:
            for name in ("wat_conversation", "wat_command", "wat_event", "wat_extraction"):
                # Names are fixed code constants, not request input.
                conn.execute("SELECT 1 FROM " + name + " LIMIT 1").fetchone()
        return True

    def history(self, conversation_id, message_id):
        cid, mid = scope_id(conversation_id), scope_id(message_id)
        with self.connect() as conn:
            rows = conn.execute("SELECT sequence, revision, kind, payload FROM wat_event "
                "WHERE conversation_id=%s AND payload->>'message_id'=%s ORDER BY sequence LIMIT %s",
                (cid, mid, MAX_DELTA_EVENTS+1)).fetchall()
            if len(rows) > MAX_DELTA_EVENTS:
                raise ValueError("message history exceeds response bound")
            if not rows or not any(kind == "new" for _,_,kind,_ in rows):
                return None
            refs = sorted({p["attempt_id"] for _,_,kind,p in rows if kind == "enrichment"})
            records = []
            if refs:
                records = [r[0] for r in conn.execute("SELECT record FROM wat_extraction "
                    "WHERE conversation_id=%s AND attempt_id=ANY(%s::uuid[]) ORDER BY attempt_id", (cid,refs)).fetchall()]
                if [r["attempt_id"] for r in records] != refs:
                    raise RuntimeError("missing extraction evidence")
            body = {"schema":"message-history-r1", "conversation_id":cid,"message_id":mid,
                "events":[{"sequence":seq,"revision":rev,"kind":kind,"payload":p} for seq,rev,kind,p in rows],
                "extractions":records}
            return {"body":body,"sha256":digest(body)}

    def head(self, conversation_id):
        cid = scope_id(conversation_id)
        with self.connect() as conn:
            row = conn.execute("SELECT revision FROM wat_conversation WHERE id=%s", (cid,)).fetchone()
            return row[0] if row else 0

    def delta(self, conversation_id, base, target=None):
        cid, base = scope_id(conversation_id), revision(base)
        with self.connect() as conn:
            row = conn.execute("SELECT revision FROM wat_conversation WHERE id=%s", (cid,)).fetchone()
            latest = row[0] if row else 0
            target = latest if target is None else revision(target)
            if not base <= target <= latest:
                raise ValueError("invalid delta range")
            rows = conn.execute("SELECT sequence, revision, kind, payload FROM wat_event "
                "WHERE conversation_id=%s AND revision>%s AND revision<=%s ORDER BY sequence LIMIT %s",
                (cid, base, target, MAX_DELTA_EVENTS + 1)).fetchall()
            if len(rows) > MAX_DELTA_EVENTS:
                raise ValueError("delta too large; request smaller revision range")
            refs = sorted({payload["attempt_id"] for _, _, kind, payload in rows if kind == "enrichment"})
            extractions = []
            if refs:
                extractions = [r[0] for r in conn.execute("SELECT record FROM wat_extraction "
                    "WHERE conversation_id=%s AND attempt_id=ANY(%s::uuid[]) ORDER BY attempt_id", (cid, refs)).fetchall()]
                if [r["attempt_id"] for r in extractions] != refs:
                    raise RuntimeError("missing extraction evidence")
            return delta_body(cid, base, target, rows, extractions)

    def cache_lookup(self, conversation_id, key_sha256):
        cid, k = scope_id(conversation_id), hash_value(key_sha256)
        with self.connect() as conn:
            row = conn.execute("SELECT record FROM wat_extraction WHERE conversation_id=%s "
                "AND key_sha256=%s AND status='success'", (cid, k)).fetchone()
            return {"hit": row is not None, "attempt": row[0] if row else None}
