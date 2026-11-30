"""Indexed state transitions for the append-only WAT journal.

All calls execute inside the caller's locked conversation transaction.
The in-memory Ledger remains an independent acceptance oracle.
"""
from dataclasses import asdict
from uuid import UUID, uuid5
from whatsapp_transcriber.data_hub.windowed_reconciliation import Observation, PARSER_PROJECTION, propose_windowed
from whatsapp_transcriber.data_hub.ledger import _rows
from whatsapp_transcriber.data_hub.native_extraction import normalize_key, normalize_result


class StateTransaction:
    def __init__(self, conn, cid, revision, sequence, canonical, digest, range_digest):
        self.conn, self.cid = conn, cid
        self.revision, self.sequence = revision, sequence
        self.canonical, self.digest = canonical, digest
        self.range_digest = range_digest

    def one(self, sql, args=()):
        return self.conn.execute(sql, (self.cid, *args)).fetchone()

    def run(self, sql, args=()):
        return self.conn.execute(sql, (self.cid, *args))

    def make_id(self, kind, identity, ordinal):
        return str(uuid5(UUID(self.cid), f"{kind}:{identity}:{ordinal}"))

    def emit(self, kind, payload):
        self.sequence += 1
        self.run("INSERT INTO conversation_event(conversation_id,sequence,revision,kind,payload) "
                 "VALUES (%s,%s,%s,%s,%s::jsonb)",
                 (self.sequence,self.revision,kind,self.canonical(payload)))

    def current(self, mid):
        row = self.one("SELECT current_version,current_observation FROM conversation_message "
                       "WHERE conversation_id=%s AND message_id=%s", (mid,))
        return (row[0], Observation(**row[1])) if row else None

    def create_message(self, mid, obs):
        body=self.canonical(asdict(obs))
        self.run("INSERT INTO conversation_message(conversation_id,message_id,created_sequence,current_version,current_observation,stamp) "
                 "VALUES (%s,%s,%s,1,%s::jsonb,%s)", (mid,self.sequence+1,body,obs.timestamp))
        self.run("INSERT INTO conversation_message_version(conversation_id,message_id,version,observation) "
                 "VALUES (%s,%s,1,%s::jsonb)", (mid,body))

    def link(self, iid, ordinal, mid):
        self.run("INSERT INTO conversation_import_link(conversation_id,import_id,ordinal,message_id) "
                 "VALUES (%s,%s,%s,%s)", (iid,ordinal,mid))

    def require_base(self, op):
        if op["base"] != self.revision:
            raise ValueError("stale base revision")

    def import_rows(self, op):
        rows = _rows(Observation(**row) for row in op["observations"])
        iid = self.digest({"conversation_id":self.cid,"projection":PARSER_PROJECTION,
                           "observations":[asdict(row) for row in rows]})
        old = self.one("SELECT import_id FROM conversation_import_key WHERE conversation_id=%s AND request_key=%s",
                       (op["request_key"],))
        if old and old[0] != iid:
            raise ValueError("idempotency key reused for different observations")
        receipt = self.one("SELECT receipt FROM conversation_import WHERE conversation_id=%s AND import_id=%s",(iid,))
        if receipt:
            if old is None:
                self.run("INSERT INTO conversation_import_key(conversation_id,request_key,import_id) VALUES (%s,%s,%s)",
                         (op["request_key"],iid))
            return receipt[0]
        self.require_base(op)
        # Only fetch minutes intersecting the incoming interval, plus global
        # latest as a boundary sentinel. This preserves the oracle's historical
        # conflict/new classification without scanning disjoint older history.
        from whatsapp_transcriber.data_hub.windowed_reconciliation import _validate_order
        _validate_order(rows)
        lo, hi = rows[0].minute, rows[-1].minute
        prior = self.run("SELECT message_id,current_version,current_observation,stamp,created_sequence "
            "FROM conversation_message WHERE conversation_id=%s AND stamp >= %s AND stamp <= %s "
            "ORDER BY stamp,created_sequence", (lo+":00",hi+":59")).fetchall()
        tail = self.one("SELECT message_id,current_version,current_observation,stamp,created_sequence "
            "FROM conversation_message WHERE conversation_id=%s ORDER BY stamp DESC,created_sequence DESC LIMIT 1")
        if tail and (not prior or tail[3:] > prior[-1][3:]):
            prior.append(tail)
        proposals = propose_windowed([Observation(**r[2]) for r in prior], rows)
        base=self.revision
        self.revision += 1
        new_ids,matches,conflicts,accepted=[],[],[],[]
        for obs,(kind,candidates) in zip(rows,proposals):
            if kind=="match":
                mid=str(prior[candidates[0]][0])
                v=prior[candidates[0]][1]
                self.link(iid,obs.ordinal,mid)
                matches.append([obs.ordinal,mid])
                accepted.append([obs.ordinal,mid,v])
            elif kind=="new":
                mid=self.make_id("message",iid,obs.ordinal)
                self.create_message(mid,obs)
                self.link(iid,obs.ordinal,mid)
                new_ids.append(mid)
                accepted.append([obs.ordinal,mid,1])
                self.emit("new",{"message_id":mid,"message_revision":1,"import_id":iid,"observation":asdict(obs)})
            elif kind=="conflict":
                cid=self.make_id("conflict",iid,obs.ordinal)
                versions=[[str(prior[i][0]),prior[i][1]] for i in candidates]
                record={"conflict_id":cid,"import_id":iid,"observation":asdict(obs),"candidate_versions":versions}
                self.run("INSERT INTO conversation_conflict(conversation_id,conflict_id,record) VALUES (%s,%s,%s::jsonb)",
                         (cid,self.canonical(record)))
                conflicts.append(cid)
                self.emit("conflict",record)
            else:
                raise RuntimeError("unknown reconciliation proposal")
        result={"import_id":iid,"base":base,"target":self.revision,"new_ids":new_ids,
                "matches":matches,"conflict_ids":conflicts,"accepted":accepted}
        self.run("INSERT INTO conversation_import(conversation_id,import_id,receipt) VALUES (%s,%s,%s::jsonb)",
                 (iid,self.canonical(result)))
        self.run("INSERT INTO conversation_import_key(conversation_id,request_key,import_id) VALUES (%s,%s,%s)",
                 (op["request_key"],iid))
        return result

    def resolve(self, op):
        cid, action, mid=op["conflict_id"],op["action"],op["message_id"]
        row=self.one("SELECT record,resolution FROM conversation_conflict WHERE conversation_id=%s AND conflict_id=%s",(cid,))
        if row is None:
            raise ValueError("unknown conflict")
        c,old=row
        if old:
            if (old["action"],old["requested_message_id"])!=(action,mid):
                raise ValueError("conflict already resolved differently")
            return old
        self.require_base(op)
        obs=Observation(**c["observation"])
        iid=c["import_id"]
        requested=mid
        self.revision+=1
        payload={"conflict_id":cid,"import_id":iid,"observation":asdict(obs)}
        if action=="new":
            if mid is not None:
                raise ValueError("new resolution cannot select existing identity")
            mid=self.make_id("message",iid,obs.ordinal)
            self.create_message(mid,obs)
            payload["message_revision"]=1
            kind="new"
        else:
            current=self.current(mid)
            if not current or dict(c["candidate_versions"]).get(mid)!=current[0]:
                raise ValueError("candidate missing or revision changed")
            v,previous=current
            if self.one("SELECT 1 FROM conversation_import_link WHERE conversation_id=%s AND import_id=%s AND message_id=%s",(iid,mid)):
                raise ValueError("candidate already linked to import")
            if action=="link":
                if previous.alignment_key("link")!=obs.alignment_key("link"):
                    raise ValueError("nonidentical observation requires revision")
                kind="link"
                payload["message_revision"]=v
            else:
                kind="revision"
                body=self.canonical(asdict(obs))
                self.run("INSERT INTO conversation_message_version(conversation_id,message_id,version,observation) VALUES (%s,%s,%s,%s::jsonb)",
                         (mid,v+1,body))
                self.conn.execute("UPDATE conversation_message SET current_version=%s,current_observation=%s::jsonb,stamp=%s "
                                  "WHERE conversation_id=%s AND message_id=%s",(v+1,body,obs.timestamp,self.cid,mid))
                payload.update(prior_message_revision=v,message_revision=v+1)
        self.link(iid,obs.ordinal,mid)
        payload["message_id"]=mid
        self.emit(kind,payload)
        result={"conflict_id":cid,"action":action,"requested_message_id":requested,"message_id":mid,"target":self.revision}
        self.conn.execute("UPDATE conversation_conflict SET resolution=%s::jsonb WHERE conversation_id=%s AND conflict_id=%s",
                          (self.canonical(result),self.cid,cid))
        return result

    def enrich(self, op):
        k=normalize_key(op["extraction_key"])
        ksha=self.digest(k)
        result,attempt_id=op["result"],op["attempt_id"]
        mid,v=op["message_id"],op["message_revision"]
        if k["scope"]!=self.cid or (result is None)==(attempt_id is None):
            raise ValueError("scope mismatch or invalid extraction choice")
        if result is not None:
            result=normalize_result(k["kind"],result)
        signature=self.digest({"message_id":mid,"message_revision":v,"key":k,"result":result,"attempt_id":attempt_id})
        old=self.one("SELECT signature,receipt FROM conversation_enrichment_request WHERE conversation_id=%s AND request_key=%s",
                     (op["request_key"],))
        if old:
            if old[0]!=signature:
                raise ValueError("enrichment request key reused")
            return old[1]
        self.require_base(op)
        current=self.current(mid)
        if not current or current[0]!=v:
            raise ValueError("unknown message or stale source revision")
        obs=current[1]
        if obs.attachment_sha256!=k["content_sha256"]:
            raise ValueError("extraction does not match occurrence bytes")
        if (k["kind"]=="stt" and obs.attachment_type!="audio") or (k["kind"]=="ocr" and obs.attachment_type not in ("document","image")):
            raise ValueError("incompatible attachment kind")
        existing=self.one("SELECT record FROM conversation_extraction WHERE conversation_id=%s AND key_sha256=%s AND status='success'",(ksha,))
        if attempt_id is not None:
            if not existing or existing[0]["attempt_id"]!=attempt_id:
                raise ValueError("incompatible cached attempt")
            record=existing[0]
        elif existing:
            record=existing[0]
            if record["result"]!=result:
                raise ValueError("successful extraction immutable; change processing key")
        else:
            aid=str(uuid5(UUID(self.cid),"extraction:"+op["request_key"]+":"+ksha))
            record={"attempt_id":aid,"key_sha256":ksha,"key":k,"result":result}
            self.run("INSERT INTO conversation_extraction(conversation_id,attempt_id,key_sha256,status,record) "
                     "VALUES (%s,%s,%s,%s,%s::jsonb)",(aid,ksha,result["status"],self.canonical(record)))
        aid,status=record["attempt_id"],record["result"]["status"]
        linked=self.one("INSERT INTO conversation_extraction_link(conversation_id,message_id,message_revision,attempt_id) "
                        "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING attempt_id",(mid,v,aid)) is not None
        if linked:
            self.revision+=1
            self.emit("enrichment",{"message_id":mid,"message_revision":v,"attempt_id":aid,
                "key_sha256":ksha,"attachment_sha256":obs.attachment_sha256,"attachment_filename":obs.attachment_filename,"status":status})
        receipt={"message_id":mid,"message_revision":v,"attempt_id":aid,"key_sha256":ksha,
                 "status":status,"target":self.revision,"linked":linked}
        self.run("INSERT INTO conversation_enrichment_request(conversation_id,request_key,signature,receipt) "
                 "VALUES (%s,%s,%s,%s::jsonb)",(op["request_key"],signature,self.canonical(receipt)))
        return receipt

    def ack(self,op):
        consumer,base,target,sha=op["consumer"],op["base"],op["target"],op["sha256"]
        if not 0<=base<target<=self.revision:
            raise ValueError("invalid acknowledgment range")
        current=self.one("SELECT revision FROM conversation_checkpoint WHERE conversation_id=%s AND consumer=%s",(consumer,))
        current=current[0] if current else 0
        previous=self.one("SELECT digest FROM conversation_ack WHERE conversation_id=%s AND consumer=%s AND base=%s AND target=%s",
                          (consumer,base,target))
        if previous:
            if previous[0]!=sha:
                raise ValueError("acknowledgment digest mismatch")
            return current
        if base!=current or self.range_digest(self.conn,self.cid,base,target)!=sha:
            raise ValueError("noncontiguous acknowledgment or digest mismatch")
        self.run("INSERT INTO conversation_ack(conversation_id,consumer,base,target,digest) VALUES (%s,%s,%s,%s,%s)",
                 (consumer,base,target,sha))
        self.run("INSERT INTO conversation_checkpoint(conversation_id,consumer,revision,digest) VALUES (%s,%s,%s,%s) "
                 "ON CONFLICT (conversation_id,consumer) DO UPDATE SET revision=EXCLUDED.revision,digest=EXCLUDED.digest",
                 (consumer,target,sha))
        return target

    def apply(self,op):
        return {"import":self.import_rows,"resolve":self.resolve,"enrich":self.enrich,"ack":self.ack}[op["kind"]](op)
