"""Materialized transactional conversation state plus append-only audit journal."""
import json
import re
from dataclasses import asdict, is_dataclass, fields
from hashlib import sha256
from uuid import UUID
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
            for name in ("conversation","conversation_command","conversation_event","conversation_extraction","conversation_message","conversation_message_version","conversation_conflict","conversation_import","conversation_import_key","conversation_import_link","conversation_extraction_link","conversation_enrichment_request","conversation_checkpoint","conversation_ack"):
                # Names are fixed code constants, not request input.
                conn.execute("SELECT 1 FROM " + name + " LIMIT 1").fetchone()
        return True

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
