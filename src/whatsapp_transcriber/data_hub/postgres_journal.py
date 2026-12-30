"""Materialized transactional conversation state plus append-only audit journal."""
import json
import re
from dataclasses import asdict, is_dataclass, fields
from hashlib import sha256
from uuid import UUID, uuid4
from contextlib import contextmanager
from threading import Lock
from whatsapp_transcriber.data_hub.materialized_state import StateTransaction

from whatsapp_transcriber.data_hub.ledger import Ledger
from whatsapp_transcriber.data_hub.windowed_reconciliation import Observation, PARSER_PROJECTION
from whatsapp_transcriber.data_hub.native_extraction import normalize_key, normalize_result

MAX_BODY = 16 * 1024 * 1024
MAX_DELTA_EVENTS = 20000
MAX_PAGE_BYTES = 24 * 1024 * 1024
MAX_PAGE_EVENTS = 1000
MAX_METADATA_BYTES = 16384
VALID_ROLES = ("producer", "consumer", "admin")
VALID_PERMISSIONS = frozenset({"read", "import", "enrich", "cache", "resolve", "ack"})
CONSUMER_ALLOWED_PERMISSIONS = frozenset({"read", "ack"})
PRODUCER_DEFAULT_PERMISSIONS = ("cache", "enrich", "import", "read", "resolve")


def _validate_label(value):
    if type(value) is not str:
        raise ValueError("invalid label")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 256:
        raise ValueError("invalid label")
    return cleaned


def _validate_optional_name(value, field_name="consumer"):
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError(f"invalid {field_name}")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 256:
        raise ValueError(f"invalid {field_name}")
    return cleaned


def _validate_metadata(value):
    if value is None:
        return {}
    if type(value) is not dict:
        raise ValueError("metadata must be an object")
    raw = canonical(value)
    if len(raw.encode("utf-8")) > MAX_METADATA_BYTES:
        raise ValueError("metadata too large")
    return json.loads(raw)


def _normalize_permissions(role, permissions, consumer=None):
    if role not in VALID_ROLES:
        raise ValueError("invalid role")
    if not isinstance(permissions, (list, tuple, set, frozenset)) or not permissions:
        raise ValueError("invalid permissions")
    if any(type(p) is not str for p in permissions):
        raise ValueError("invalid permissions")
    perms = frozenset(permissions)
    if not perms <= VALID_PERMISSIONS:
        raise ValueError("unknown permission")
    if role == "consumer" and not perms <= CONSUMER_ALLOWED_PERMISSIONS:
        raise ValueError("consumer principal cannot hold producer permissions")
    bound_consumer = _validate_optional_name(consumer, "consumer")
    if "ack" in perms and bound_consumer is None:
        raise ValueError("ack grant requires bound consumer")
    return tuple(sorted(perms)), bound_consumer


def _iso_ts(value):
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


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


def event_record(row):
    seq, rev, kind, payload = row
    return {"sequence":seq,"revision":rev,"kind":kind,"payload":payload}


def range_digest(conn, cid, base, target):
    """Stream the exact canonical r2 full-range bytes; bounded client memory.

    No historical commands are replayed. Cost is proportional to the selected
    range, including distinct referenced extraction evidence, not lifetime state.
    """
    h = sha256()
    def add(s):
        h.update(s.encode("utf-8"))
    add('{"base_revision":'+canonical(base)+',"conversation_id":'+canonical(cid)+',"events":[')
    with conn.cursor(name="conversation_digest_events") as cur:
        cur.itersize = 8
        cur.execute("SELECT sequence,revision,kind,payload FROM conversation_event "
                    "WHERE conversation_id=%s AND revision>%s AND revision<=%s ORDER BY sequence",
                    (cid,base,target))
        first=True
        for row in cur:
            if not first:
                add(",")
            first=False
            add(canonical(event_record(row)))
    add('],"extractions":[')
    with conn.cursor(name="conversation_digest_extractions") as cur:
        cur.itersize = 2
        cur.execute("SELECT x.record FROM (SELECT DISTINCT (payload->>'attempt_id')::uuid AS aid "
                    "FROM conversation_event WHERE conversation_id=%s AND revision>%s AND revision<=%s "
                    "AND kind='enrichment') r LEFT JOIN conversation_extraction x "
                    "ON x.conversation_id=%s AND x.attempt_id=r.aid ORDER BY r.aid",(cid,base,target,cid))
        first=True
        for (record,) in cur:
            if record is None:
                raise RuntimeError("missing extraction record")
            if not first:
                add(",")
            first=False
            add(canonical(record))
    add('],"schema":"synthetic-delta-r2","target_revision":'+canonical(target)+'}')
    return h.hexdigest()


class PostgresJournal:
    def __init__(self, dsn, schema="conversation_sync", *, min_size=1, max_size=5,
                 pool_timeout=5, lock_timeout_ms=3000, statement_timeout_ms=10000):
        if not re.fullmatch("[a-z][a-z0-9_]{0,62}", schema):
            raise ValueError("invalid trusted schema")
        if not 0<=min_size<=max_size<=10 or max_size<1:
            raise ValueError("invalid pool bounds")
        if any(type(v) is not int or not 1<=v<=60000 for v in (lock_timeout_ms,statement_timeout_ms)):
            raise ValueError("invalid DB timeout")
        from psycopg_pool import ConnectionPool
        self.dsn,self.schema=dsn,schema
        self.lock_timeout_ms,self.statement_timeout_ms=lock_timeout_ms,statement_timeout_ms
        self._open_lock=Lock()
        self._opened=False
        self.pool=ConnectionPool(dsn, kwargs={"connect_timeout":5}, min_size=min_size,
            max_size=max_size, timeout=pool_timeout, max_waiting=20, open=False)

    def open(self):
        with self._open_lock:
            if not self._opened:
                self.pool.open(wait=True,timeout=5)
                self._opened=True

    def close(self):
        with self._open_lock:
            if self._opened:
                self.pool.close()
                self._opened=False

    @contextmanager
    def connect(self):
        from psycopg import sql
        self.open()
        with self.pool.connection() as conn:
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
            conn.execute("SELECT set_config('lock_timeout',%s,true),set_config('statement_timeout',%s,true)",
                         (str(self.lock_timeout_ms)+"ms",str(self.statement_timeout_ms)+"ms"))
            yield conn

    def apply(self, conversation_id, operation):
        cid,op=scope_id(conversation_id),normalized_operation(operation)
        d=digest(op)
        with self.connect() as conn:
            conn.execute("INSERT INTO conversation(id) VALUES (%s) ON CONFLICT DO NOTHING",(cid,))
            rev,count,seq,journal_bytes=conn.execute(
                "SELECT revision,command_count,event_count,journal_bytes FROM conversation "
                "WHERE id=%s FOR UPDATE",(cid,)).fetchone()
            old=conn.execute("SELECT receipt_sha256,receipt FROM conversation_command WHERE conversation_id=%s AND digest=%s",
                             (cid,d)).fetchone()
            if old is not None:
                if digest(old[1])!=old[0]:
                    raise RuntimeError("receipt integrity mismatch")
                return old[1]
            tx=StateTransaction(conn,cid,rev,seq,canonical,digest,range_digest)
            result=tx.apply(op)
            size=len(canonical(op).encode("utf-8"))
            conn.execute("INSERT INTO conversation_command(conversation_id,ordinal,digest,operation,receipt_sha256,receipt) "
                         "VALUES (%s,%s,%s,%s::jsonb,%s,%s::jsonb)",
                         (cid,count+1,d,canonical(op),digest(result),canonical(result)))
            conn.execute("UPDATE conversation SET revision=%s,command_count=%s,event_count=%s,journal_bytes=%s WHERE id=%s",
                         (tx.revision,count+1,tx.sequence,journal_bytes+size,cid))
            return result

    def ready(self):
        with self.connect() as conn:
            for name in ("conversation","conversation_command","conversation_event","conversation_extraction","conversation_message","conversation_message_version","conversation_conflict","conversation_import","conversation_import_key","conversation_import_link","conversation_extraction_link","conversation_enrichment_request","conversation_checkpoint","conversation_ack","conversation_principal","conversation_metadata","conversation_grant"):
                # Names are fixed code constants, not request input.
                conn.execute("SELECT 1 FROM " + name + " LIMIT 1").fetchone()
        return True

    def _principal_dict(self, row):
        pid, thash, role, label, consumer, metadata, created_at, revoked_at = row
        return {
            "principal_id": str(pid),
            "token_sha256": thash,
            "role": role,
            "label": label,
            "consumer": consumer,
            "metadata": metadata if metadata is not None else {},
            "created_at": _iso_ts(created_at),
            "revoked_at": _iso_ts(revoked_at),
            "active": revoked_at is None,
        }

    def authenticate_principal(self, token_sha256):
        thash = hash_value(token_sha256)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT principal_id, token_sha256, role, label, consumer, metadata, created_at, revoked_at "
                "FROM conversation_principal WHERE token_sha256=%s",
                (thash,),
            ).fetchone()
            return self._principal_dict(row) if row else None

    def authorize_db_grant(self, principal_id, conversation_id, permission):
        pid, cid = scope_id(principal_id), scope_id(conversation_id)
        if permission not in VALID_PERMISSIONS:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT p.principal_id, p.role, p.consumer, g.permissions, g.consumer "
                "FROM conversation_grant g "
                "JOIN conversation_principal p ON p.principal_id = g.principal_id "
                "WHERE g.principal_id=%s AND g.conversation_id=%s AND p.revoked_at IS NULL",
                (pid, cid),
            ).fetchone()
            if not row:
                return None
            _, role, p_consumer, perms, g_consumer = row
            perms_set = frozenset(perms or ())
            if permission not in perms_set:
                return None
            if role == "consumer" and permission not in CONSUMER_ALLOWED_PERMISSIONS:
                return None
            return {
                "principal_id": pid,
                "conversation_id": cid,
                "role": role,
                "permissions": sorted(perms_set),
                "consumer": g_consumer or p_consumer,
            }

    def create_principal(
        self,
        token_sha256,
        role,
        label,
        *,
        consumer=None,
        metadata=None,
        principal_id=None,
    ):
        thash = hash_value(token_sha256)
        if role not in VALID_ROLES:
            raise ValueError("invalid role")
        clean_label = _validate_label(label)
        clean_consumer = _validate_optional_name(consumer, "consumer")
        clean_meta = _validate_metadata(metadata)
        requested_pid = scope_id(principal_id) if principal_id is not None else None
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT principal_id, token_sha256, role, label, consumer, metadata, created_at, revoked_at "
                "FROM conversation_principal WHERE token_sha256=%s FOR UPDATE",
                (thash,),
            ).fetchone()
            if existing is not None:
                cur = self._principal_dict(existing)
                if (
                    (requested_pid is not None and cur["principal_id"] != requested_pid)
                    or cur["role"] != role
                    or cur["label"] != clean_label
                    or cur["consumer"] != clean_consumer
                    or cur["metadata"] != clean_meta
                ):
                    raise ValueError("token_sha256 already registered with different attributes")
                return {**cur, "created": False}
            pid = requested_pid or str(uuid4())
            row = conn.execute(
                "INSERT INTO conversation_principal(principal_id, token_sha256, role, label, consumer, metadata) "
                "VALUES (%s, %s, %s, %s, %s, %s::jsonb) "
                "RETURNING principal_id, token_sha256, role, label, consumer, metadata, created_at, revoked_at",
                (pid, thash, role, clean_label, clean_consumer, canonical(clean_meta)),
            ).fetchone()
            return {**self._principal_dict(row), "created": True}

    def revoke_principal(self, principal_id):
        pid = scope_id(principal_id)
        with self.connect() as conn:
            row = conn.execute(
                "UPDATE conversation_principal SET revoked_at = COALESCE(revoked_at, now()) "
                "WHERE principal_id=%s "
                "RETURNING principal_id, token_sha256, role, label, consumer, metadata, created_at, revoked_at",
                (pid,),
            ).fetchone()
            if not row:
                raise ValueError("unknown principal")
            return self._principal_dict(row)

    def grant_conversation(
        self,
        principal_id,
        conversation_id,
        permissions,
        *,
        consumer=None,
        granted_by_principal_id=None,
    ):
        pid, cid = scope_id(principal_id), scope_id(conversation_id)
        granter_id = scope_id(granted_by_principal_id) if granted_by_principal_id is not None else None
        with self.connect() as conn:
            prow = conn.execute(
                "SELECT role, consumer, revoked_at FROM conversation_principal WHERE principal_id=%s FOR UPDATE",
                (pid,),
            ).fetchone()
            if not prow:
                raise ValueError("unknown principal")
            role, p_consumer, revoked_at = prow
            if revoked_at is not None:
                raise ValueError("cannot grant conversation to revoked principal")
            effective_consumer = consumer if consumer is not None else p_consumer
            norm_perms, bound_consumer = _normalize_permissions(role, permissions, effective_consumer)
            conn.execute("INSERT INTO conversation(id) VALUES (%s) ON CONFLICT DO NOTHING", (cid,))
            row = conn.execute(
                "INSERT INTO conversation_grant(principal_id, conversation_id, permissions, consumer, granted_by_principal_id) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (principal_id, conversation_id) DO UPDATE SET "
                "permissions=EXCLUDED.permissions, consumer=EXCLUDED.consumer, "
                "granted_at=now(), granted_by_principal_id=EXCLUDED.granted_by_principal_id "
                "RETURNING principal_id, conversation_id, permissions, consumer, granted_at, granted_by_principal_id",
                (pid, cid, list(norm_perms), bound_consumer, granter_id),
            ).fetchone()
            return {
                "principal_id": str(row[0]),
                "conversation_id": str(row[1]),
                "permissions": sorted(row[2]),
                "consumer": row[3],
                "granted_at": _iso_ts(row[4]),
                "granted_by_principal_id": str(row[5]) if row[5] is not None else None,
            }

    def revoke_grant(self, principal_id, conversation_id):
        pid, cid = scope_id(principal_id), scope_id(conversation_id)
        with self.connect() as conn:
            row = conn.execute(
                "DELETE FROM conversation_grant WHERE principal_id=%s AND conversation_id=%s "
                "RETURNING principal_id, conversation_id",
                (pid, cid),
            ).fetchone()
            return {"principal_id": pid, "conversation_id": cid, "revoked": row is not None}

    def list_principals(self):
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT principal_id, token_sha256, role, label, consumer, metadata, created_at, revoked_at "
                "FROM conversation_principal ORDER BY created_at, principal_id"
            ).fetchall()
            return [self._principal_dict(row) for row in rows]

    def list_grants(self, conversation_id=None, principal_id=None):
        cid = scope_id(conversation_id) if conversation_id is not None else None
        pid = scope_id(principal_id) if principal_id is not None else None
        clauses = []
        args = []
        if cid is not None:
            clauses.append("conversation_id=%s")
            args.append(cid)
        if pid is not None:
            clauses.append("principal_id=%s")
            args.append(pid)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT principal_id, conversation_id, permissions, consumer, granted_at, granted_by_principal_id "
                "FROM conversation_grant" + where + " ORDER BY conversation_id, principal_id",
                tuple(args),
            ).fetchall()
            return [
                {
                    "principal_id": str(r[0]),
                    "conversation_id": str(r[1]),
                    "permissions": sorted(r[2]),
                    "consumer": r[3],
                    "granted_at": _iso_ts(r[4]),
                    "granted_by_principal_id": str(r[5]) if r[5] is not None else None,
                }
                for r in rows
            ]

    def create_conversation(self, owner_principal_id, label, idempotency_key, metadata=None):
        owner_id = scope_id(owner_principal_id)
        clean_label = _validate_label(label)
        ikey = key(idempotency_key)
        clean_meta = _validate_metadata(metadata)
        req_digest = digest({"label": clean_label, "metadata": clean_meta})
        with self.connect() as conn:
            prow = conn.execute(
                "SELECT role, revoked_at FROM conversation_principal WHERE principal_id=%s FOR UPDATE",
                (owner_id,),
            ).fetchone()
            if not prow or prow[1] is not None or prow[0] not in ("producer", "admin"):
                raise PermissionError("principal not authorized to create conversations")
            existing = conn.execute(
                "SELECT m.conversation_id, m.label, m.owner_principal_id, m.idempotency_key, "
                "m.request_digest, m.metadata, m.created_at, g.permissions "
                "FROM conversation_metadata m "
                "LEFT JOIN conversation_grant g "
                "ON g.conversation_id = m.conversation_id AND g.principal_id = m.owner_principal_id "
                "WHERE m.owner_principal_id=%s AND m.idempotency_key=%s",
                (owner_id, ikey),
            ).fetchone()
            if existing is not None:
                if existing[4] != req_digest:
                    raise ValueError("idempotency key reused with different parameters")
                return {
                    "conversation_id": str(existing[0]),
                    "label": existing[1],
                    "owner_principal_id": str(existing[2]),
                    "idempotency_key": existing[3],
                    "metadata": existing[5] if existing[5] is not None else {},
                    "created_at": _iso_ts(existing[6]),
                    "permissions": sorted(existing[7] or ()),
                    "created": False,
                }
            cid = str(uuid4())
            conn.execute("INSERT INTO conversation(id) VALUES (%s)", (cid,))
            meta_row = conn.execute(
                "INSERT INTO conversation_metadata(conversation_id, label, owner_principal_id, idempotency_key, request_digest, metadata) "
                "VALUES (%s, %s, %s, %s, %s, %s::jsonb) RETURNING created_at",
                (cid, clean_label, owner_id, ikey, req_digest, canonical(clean_meta)),
            ).fetchone()
            conn.execute(
                "INSERT INTO conversation_grant(principal_id, conversation_id, permissions, granted_by_principal_id) "
                "VALUES (%s, %s, %s, %s)",
                (owner_id, cid, list(PRODUCER_DEFAULT_PERMISSIONS), owner_id),
            )
            return {
                "conversation_id": cid,
                "label": clean_label,
                "owner_principal_id": owner_id,
                "idempotency_key": ikey,
                "metadata": clean_meta,
                "created_at": _iso_ts(meta_row[0]),
                "permissions": list(PRODUCER_DEFAULT_PERMISSIONS),
                "created": True,
            }

    def list_conversations_for_principal(self, principal_id, legacy_conversation_ids=()):
        items = {}
        with self.connect() as conn:
            if principal_id is not None:
                pid = scope_id(principal_id)
                rows = conn.execute(
                    "SELECT g.conversation_id, m.label, m.owner_principal_id, m.metadata, m.created_at, "
                    "COALESCE(c.revision, 0), g.permissions "
                    "FROM conversation_grant g "
                    "JOIN conversation_principal p ON p.principal_id = g.principal_id "
                    "LEFT JOIN conversation_metadata m ON m.conversation_id = g.conversation_id "
                    "LEFT JOIN conversation c ON c.id = g.conversation_id "
                    "WHERE g.principal_id=%s AND p.revoked_at IS NULL AND 'read' = ANY(g.permissions)",
                    (pid,),
                ).fetchall()
                for cid, label, owner_id, metadata, created_at, rev, perms in rows:
                    key_cid = str(cid)
                    items[key_cid] = {
                        "conversation_id": key_cid,
                        "label": label,
                        "owner_principal_id": str(owner_id) if owner_id is not None else None,
                        "metadata": metadata if metadata is not None else {},
                        "created_at": _iso_ts(created_at),
                        "revision": rev,
                        "permissions": sorted(perms or ()),
                        "source": "db",
                    }
            legacy_cids = [scope_id(c) for c in legacy_conversation_ids if scope_id(c) not in items]
            if legacy_cids:
                rows = conn.execute(
                    "SELECT u.id, m.label, m.owner_principal_id, m.metadata, m.created_at, COALESCE(c.revision, 0) "
                    "FROM unnest(%s::uuid[]) AS u(id) "
                    "LEFT JOIN conversation_metadata m ON m.conversation_id = u.id "
                    "LEFT JOIN conversation c ON c.id = u.id",
                    (legacy_cids,),
                ).fetchall()
                for cid, label, owner_id, metadata, created_at, rev in rows:
                    key_cid = str(cid)
                    items[key_cid] = {
                        "conversation_id": key_cid,
                        "label": label,
                        "owner_principal_id": str(owner_id) if owner_id is not None else None,
                        "metadata": metadata if metadata is not None else {},
                        "created_at": _iso_ts(created_at),
                        "revision": rev,
                        "permissions": ["read"],
                        "source": "legacy",
                    }
        return [items[k] for k in sorted(items)]

    def history(self, conversation_id, message_id):
        cid, mid = scope_id(conversation_id), scope_id(message_id)
        with self.connect() as conn:
            rows = conn.execute("SELECT sequence, revision, kind, payload FROM conversation_event "
                "WHERE conversation_id=%s AND payload->>'message_id'=%s ORDER BY sequence LIMIT %s",
                (cid, mid, MAX_DELTA_EVENTS+1)).fetchall()
            if len(rows) > MAX_DELTA_EVENTS:
                raise ValueError("message history exceeds response bound")
            if not rows or not any(kind == "new" for _,_,kind,_ in rows):
                return None
            refs = sorted({p["attempt_id"] for _,_,kind,p in rows if kind == "enrichment"})
            records = []
            if refs:
                records = [r[0] for r in conn.execute("SELECT record FROM conversation_extraction "
                    "WHERE conversation_id=%s AND attempt_id=ANY(%s::uuid[]) ORDER BY attempt_id", (cid,refs)).fetchall()]
                if [r["attempt_id"] for r in records] != refs:
                    raise RuntimeError("missing extraction record")
            body = {"schema":"message-history-r1", "conversation_id":cid,"message_id":mid,
                "events":[{"sequence":seq,"revision":rev,"kind":kind,"payload":p} for seq,rev,kind,p in rows],
                "extractions":records}
            return {"body":body,"sha256":digest(body)}

    def head(self, conversation_id):
        cid = scope_id(conversation_id)
        with self.connect() as conn:
            row = conn.execute("SELECT revision FROM conversation WHERE id=%s", (cid,)).fetchone()
            return row[0] if row else 0

    def _bounds(self, conn, cid, base, target):
        row=conn.execute("SELECT revision FROM conversation WHERE id=%s",(cid,)).fetchone()
        latest=row[0] if row else 0
        target=latest if target is None else revision(target)
        if not base<=target<=latest:
            raise ValueError("invalid delta range")
        return target

    def _page_records(self,conn,cid,base,target,after,limit):
        if after and not conn.execute("SELECT 1 FROM conversation_event WHERE conversation_id=%s AND sequence=%s "
                    "AND revision>%s AND revision<=%s",(cid,after,base,target)).fetchone():
            raise ValueError("cursor outside pinned revision range")
        rows,records=[],{}
        used=0
        more=False
        with conn.cursor(name="conversation_page_events") as cur:
            cur.itersize=4
            cur.execute("SELECT sequence,revision,kind,payload FROM conversation_event WHERE conversation_id=%s "
                        "AND revision>%s AND revision<=%s AND sequence>%s ORDER BY sequence LIMIT %s",
                        (cid,base,target,after,limit+1))
            for row in cur:
                if len(rows)>=limit:
                    more=True
                    break
                record=None
                if row[2]=="enrichment" and row[3]["attempt_id"] not in records:
                    aid=row[3]["attempt_id"]
                    hit=conn.execute("SELECT record FROM conversation_extraction WHERE conversation_id=%s AND attempt_id=%s",(cid,aid)).fetchone()
                    if not hit:
                        raise RuntimeError("missing extraction record")
                    record=hit[0]
                size=len(canonical(event_record(row)).encode("utf-8"))+1
                if record is not None:
                    size+=len(canonical(record).encode("utf-8"))+1
                if used+size>MAX_PAGE_BYTES:
                    if not rows:
                        raise ValueError("single event exceeds response bound")
                    more=True
                    break
                rows.append(row)
                used+=size
                if record is not None:
                    records[record["attempt_id"]]=record
        return rows,[records[k] for k in sorted(records)],more

    def delta(self, conversation_id, base, target=None):
        cid,base=scope_id(conversation_id),revision(base)
        with self.connect() as conn:
            target=self._bounds(conn,cid,base,target)
            rows,records,more=self._page_records(conn,cid,base,target,0,MAX_DELTA_EVENTS)
            if more:
                raise ValueError("delta exceeds response bound; request paginated range")
            return delta_body(cid,base,target,rows,records)

    def delta_page(self,conversation_id,base,target=None,after_sequence=0,limit=MAX_PAGE_EVENTS):
        cid,base=scope_id(conversation_id),revision(base)
        after=revision(after_sequence)
        if type(limit) is not int or not 1<=limit<=MAX_DELTA_EVENTS:
            raise ValueError("invalid page size")
        if after and target is None:
            raise ValueError("continuation requires pinned target")
        with self.connect() as conn:
            target=self._bounds(conn,cid,base,target)
            rows,records,more=self._page_records(conn,cid,base,target,after,limit)
            # Every page is independently verified. The immutable range hash is
            # the same as the old unpaginated delta SHA, regardless of page size.
            page={"schema":"delta-page-r1","conversation_id":cid,"base":base,"target":target,
                  "after_sequence":after,"has_more":more,
                  "next_after_sequence":rows[-1][0] if more else None,
                  "events":[event_record(row) for row in rows],"extractions":records,
                  "range_sha256":range_digest(conn,cid,base,target)}
            return {**page,"sha256":digest(page)}

    def cache_lookup(self, conversation_id, key_sha256):
        cid, k = scope_id(conversation_id), hash_value(key_sha256)
        with self.connect() as conn:
            row = conn.execute("SELECT record FROM conversation_extraction WHERE conversation_id=%s "
                "AND key_sha256=%s AND status='success'", (cid, k)).fetchone()
            return {"hit": row is not None, "attempt": row[0] if row else None}
