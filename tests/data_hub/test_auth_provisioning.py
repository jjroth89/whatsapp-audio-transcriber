"""Synthetic tests for WAT #9 Phase 2: DB-backed auth & dynamic provisioning."""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from tests.data_hub.test_conversation_sync_service import (
    A,
    B,
    CID,
    HAS_API,
    OTHER,
    Oracle,
    PostgresFixture,
    proposal,
)
from tests.data_hub.test_native_extraction import key as extraction_key, native_audio
from whatsapp_transcriber.data_hub import auth_admin
from whatsapp_transcriber.data_hub.client import Client, prepare
from whatsapp_transcriber.data_hub.delta_artifact import validate_delta
from whatsapp_transcriber.data_hub.native_extraction import normalize_native
from whatsapp_transcriber.data_hub.postgres_journal import (
    CONSUMER_ALLOWED_PERMISSIONS,
    PRODUCER_DEFAULT_PERMISSIONS,
    VALID_ROLES,
    PostgresJournal,
    _normalize_permissions,
    _validate_label,
    _validate_metadata,
    digest,
    hash_value,
    scope_id,
)
from whatsapp_transcriber.data_hub.windowed_reconciliation import (
    PARSER_PROJECTION,
    parse_observations,
)

ADMIN_TOKEN = "synthetic-admin-token"
PRODUCER_A_TOKEN = "synthetic-producer-a-token"
PRODUCER_B_TOKEN = "synthetic-producer-b-token"
CONSUMER_TOKEN = "synthetic-consumer-token"
LEGACY_TOKEN = "synthetic-legacy-token"
AUDIO_HASH = "d" * 64
AUDIO_CHAT = "01/01/2026, 10:00 - Ana: AUD-1.opus (arquivo anexado)\n"


def _sha(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class AuthOracle(Oracle):
    """In-memory double matching PostgresJournal Phase 2 auth/provisioning contracts."""

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self.principals: dict[str, dict] = {}
        self.tokens: dict[str, str] = {}
        self.conv_meta: dict[str, dict] = {}
        self.conv_meta_keys: dict[tuple[str, str], str] = {}
        self.grants: dict[tuple[str, str], dict] = {}

    def cache_lookup(self, cid, key_sha256):
        return self.ledger(cid).cache_lookup(key_sha256)

    def authenticate_principal(self, token_sha256):
        thash = hash_value(token_sha256)
        with self._lock:
            pid = self.tokens.get(thash)
            return dict(self.principals[pid]) if pid else None

    def authorize_db_grant(self, principal_id, conversation_id, permission):
        pid, cid = scope_id(principal_id), scope_id(conversation_id)
        with self._lock:
            p = self.principals.get(pid)
            g = self.grants.get((pid, cid))
            if not p or not p["active"] or not g:
                return None
            if permission not in g["permissions"]:
                return None
            if p["role"] == "consumer" and permission not in CONSUMER_ALLOWED_PERMISSIONS:
                return None
            return {
                "principal_id": pid,
                "conversation_id": cid,
                "role": p["role"],
                "permissions": sorted(g["permissions"]),
                "consumer": g["consumer"] or p["consumer"],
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
        clean_meta = _validate_metadata(metadata)
        requested_pid = scope_id(principal_id) if principal_id is not None else None
        with self._lock:
            existing_pid = self.tokens.get(thash)
            if existing_pid:
                cur = self.principals[existing_pid]
                if (
                    (requested_pid is not None and cur["principal_id"] != requested_pid)
                    or cur["role"] != role
                    or cur["label"] != clean_label
                    or cur["consumer"] != consumer
                    or cur["metadata"] != clean_meta
                ):
                    raise ValueError("token_sha256 already registered with different attributes")
                return {**cur, "created": False}
            pid = requested_pid or str(uuid4())
            rec = {
                "principal_id": pid,
                "token_sha256": thash,
                "role": role,
                "label": clean_label,
                "consumer": consumer,
                "metadata": clean_meta,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "revoked_at": None,
                "active": True,
            }
            self.principals[pid] = rec
            self.tokens[thash] = pid
            return {**rec, "created": True}

    def revoke_principal(self, principal_id):
        pid = scope_id(principal_id)
        with self._lock:
            if pid not in self.principals:
                raise ValueError("unknown principal")
            rec = self.principals[pid]
            if rec["revoked_at"] is None:
                rec["revoked_at"] = datetime.now(timezone.utc).isoformat()
                rec["active"] = False
            return dict(rec)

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
        with self._lock:
            p = self.principals.get(pid)
            if not p:
                raise ValueError("unknown principal")
            if not p["active"]:
                raise ValueError("cannot grant conversation to revoked principal")
            effective_consumer = consumer if consumer is not None else p["consumer"]
            norm_perms, bound_consumer = _normalize_permissions(
                p["role"], permissions, effective_consumer
            )
            self.ledger(cid)
            rec = {
                "principal_id": pid,
                "conversation_id": cid,
                "permissions": list(norm_perms),
                "consumer": bound_consumer,
                "granted_at": datetime.now(timezone.utc).isoformat(),
                "granted_by_principal_id": granted_by_principal_id,
            }
            self.grants[(pid, cid)] = rec
            return dict(rec)

    def revoke_grant(self, principal_id, conversation_id):
        pid, cid = scope_id(principal_id), scope_id(conversation_id)
        with self._lock:
            removed = self.grants.pop((pid, cid), None) is not None
            return {"principal_id": pid, "conversation_id": cid, "revoked": removed}

    def list_principals(self):
        with self._lock:
            return [dict(v) for v in self.principals.values()]

    def list_grants(self, conversation_id=None, principal_id=None):
        cid = scope_id(conversation_id) if conversation_id is not None else None
        pid = scope_id(principal_id) if principal_id is not None else None
        with self._lock:
            out = []
            for (gpid, gcid), rec in sorted(self.grants.items()):
                if cid is not None and gcid != cid:
                    continue
                if pid is not None and gpid != pid:
                    continue
                out.append(dict(rec))
            return out

    def create_conversation(self, owner_principal_id, label, idempotency_key, metadata=None):
        owner_id = scope_id(owner_principal_id)
        clean_label = _validate_label(label)
        if type(idempotency_key) is not str or not idempotency_key.strip() or len(idempotency_key) > 256:
            raise ValueError("invalid key")
        clean_meta = _validate_metadata(metadata)
        req_digest = digest({"label": clean_label, "metadata": clean_meta})
        with self._lock:
            p = self.principals.get(owner_id)
            if not p or not p["active"] or p["role"] not in ("producer", "admin"):
                raise PermissionError("principal not authorized to create conversations")
            existing_cid = self.conv_meta_keys.get((owner_id, idempotency_key))
            if existing_cid:
                meta = self.conv_meta[existing_cid]
                if meta["request_digest"] != req_digest:
                    raise ValueError("idempotency key reused with different parameters")
                g = self.grants.get((owner_id, existing_cid))
                return {
                    "conversation_id": existing_cid,
                    "label": meta["label"],
                    "owner_principal_id": meta["owner_principal_id"],
                    "idempotency_key": meta["idempotency_key"],
                    "metadata": meta["metadata"],
                    "created_at": meta["created_at"],
                    "permissions": sorted(g["permissions"]) if g else [],
                    "created": False,
                }
            cid = str(uuid4())
            self.ledger(cid)
            created_at = datetime.now(timezone.utc).isoformat()
            self.conv_meta[cid] = {
                "conversation_id": cid,
                "label": clean_label,
                "owner_principal_id": owner_id,
                "idempotency_key": idempotency_key,
                "request_digest": req_digest,
                "metadata": clean_meta,
                "created_at": created_at,
            }
            self.conv_meta_keys[(owner_id, idempotency_key)] = cid
            self.grants[(owner_id, cid)] = {
                "principal_id": owner_id,
                "conversation_id": cid,
                "permissions": list(PRODUCER_DEFAULT_PERMISSIONS),
                "consumer": None,
                "granted_at": created_at,
                "granted_by_principal_id": owner_id,
            }
            return {
                "conversation_id": cid,
                "label": clean_label,
                "owner_principal_id": owner_id,
                "idempotency_key": idempotency_key,
                "metadata": clean_meta,
                "created_at": created_at,
                "permissions": list(PRODUCER_DEFAULT_PERMISSIONS),
                "created": True,
            }

    def list_conversations_for_principal(self, principal_id, legacy_conversation_ids=()):
        items = {}
        with self._lock:
            if principal_id is not None:
                pid = scope_id(principal_id)
                p = self.principals.get(pid)
                if p and p["active"]:
                    for (gpid, gcid), g in self.grants.items():
                        if gpid == pid and "read" in g["permissions"]:
                            m = self.conv_meta.get(gcid)
                            items[gcid] = {
                                "conversation_id": gcid,
                                "label": m["label"] if m else None,
                                "owner_principal_id": m["owner_principal_id"] if m else None,
                                "metadata": m["metadata"] if m else {},
                                "created_at": m["created_at"] if m else None,
                                "revision": self.head(gcid),
                                "permissions": sorted(g["permissions"]),
                                "source": "db",
                            }
            for raw_cid in legacy_conversation_ids:
                cid = scope_id(raw_cid)
                if cid in items:
                    continue
                m = self.conv_meta.get(cid)
                items[cid] = {
                    "conversation_id": cid,
                    "label": m["label"] if m else None,
                    "owner_principal_id": m["owner_principal_id"] if m else None,
                    "metadata": m["metadata"] if m else {},
                    "created_at": m["created_at"] if m else None,
                    "revision": self.head(cid),
                    "permissions": ["read"],
                    "source": "legacy",
                }
        return [items[k] for k in sorted(items)]


@unittest.skipUnless(HAS_API, "FastAPI/httpx service test dependencies not installed")
class AuthProvisioningApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from whatsapp_transcriber.data_hub.conversation_sync_api import (
            create_app,
            grants_from_json,
        )

        self.oracle = AuthOracle()
        self.admin = self.oracle.create_principal(_sha(ADMIN_TOKEN), "admin", "synthetic-admin")
        self.prod_a = self.oracle.create_principal(_sha(PRODUCER_A_TOKEN), "producer", "producer-a")
        self.prod_b = self.oracle.create_principal(_sha(PRODUCER_B_TOKEN), "producer", "producer-b")
        self.consumer = self.oracle.create_principal(
            _sha(CONSUMER_TOKEN), "consumer", "consumer-alpha", consumer="consumer-alpha"
        )
        legacy_grants = grants_from_json(
            json.dumps(
                [
                    {
                        "conversation_id": CID,
                        "token_sha256": _sha(LEGACY_TOKEN),
                        "permissions": ["read", "import"],
                    }
                ]
            )
        )
        self.client = TestClient(create_app(self.oracle, legacy_grants))

    def test_idempotent_create_and_full_producer_lifecycle(self):
        # Caller-supplied conversation_id rejected.
        bad = self.client.post(
            "/v1/conversations",
            json={"label": "Bad", "idempotency_key": "k0", "conversation_id": OTHER},
            headers=_hdr(PRODUCER_A_TOKEN),
        )
        self.assertEqual(bad.status_code, 400)

        # Missing auth rejected.
        self.assertEqual(
            self.client.post("/v1/conversations", json={"label": "X", "idempotency_key": "k1"}).status_code,
            401,
        )

        # Conflicting header vs body idempotency key rejected.
        self.assertEqual(
            self.client.post(
                "/v1/conversations",
                json={"label": "X", "idempotency_key": "k-body"},
                headers={**_hdr(PRODUCER_A_TOKEN), "Idempotency-Key": "k-header"},
            ).status_code,
            400,
        )

        # First create returns 201 with full producer permissions.
        r1 = self.client.post(
            "/v1/conversations",
            json={"label": "Synthetic Project", "idempotency_key": "proj-1", "metadata": {"channel": "wa"}},
            headers=_hdr(PRODUCER_A_TOKEN),
        )
        self.assertEqual(r1.status_code, 201)
        body1 = r1.json()
        self.assertTrue(body1["created"])
        self.assertEqual(sorted(body1["permissions"]), sorted(PRODUCER_DEFAULT_PERMISSIONS))
        cid = body1["conversation_id"]

        # Exact replay returns 200 and same UUID without duplicating.
        r2 = self.client.post(
            "/v1/conversations",
            json={"label": "Synthetic Project", "idempotency_key": "proj-1", "metadata": {"channel": "wa"}},
            headers=_hdr(PRODUCER_A_TOKEN),
        )
        self.assertEqual(r2.status_code, 200)
        self.assertFalse(r2.json()["created"])
        self.assertEqual(r2.json()["conversation_id"], cid)

        # Reuse idempotency key with different payload -> 409 conflict.
        r_conflict = self.client.post(
            "/v1/conversations",
            json={"label": "Different Label", "idempotency_key": "proj-1"},
            headers=_hdr(PRODUCER_A_TOKEN),
        )
        self.assertEqual(r_conflict.status_code, 409)

        # Immediate lifecycle: head -> import -> enrich -> cache -> conflict -> resolve -> delta -> list.
        base_url = f"/v1/conversations/{cid}"
        self.assertEqual(self.client.get(base_url + "/head", headers=_hdr(PRODUCER_A_TOKEN)).json()["revision"], 0)

        obs_1 = [asdict(r) for r in parse_observations(AUDIO_CHAT, {1: AUDIO_HASH})]
        imp_1 = {
            "base": 0,
            "request_key": "imp-1",
            "source_sha256": digest(AUDIO_CHAT),
            "projection": PARSER_PROJECTION,
            "observations": obs_1,
        }
        res_imp = self.client.post(base_url + "/operations/import", json=imp_1, headers=_hdr(PRODUCER_A_TOKEN))
        self.assertEqual(res_imp.status_code, 200)
        mid = res_imp.json()["result"]["new_ids"][0]

        ek = extraction_key(cid, AUDIO_HASH, "stt")
        enr = {
            "base": 1,
            "request_key": "enr-1",
            "message_id": mid,
            "message_revision": 1,
            "extraction_key": ek,
            "result": normalize_native("stt", native_audio("Synthetic transcript.")),
            "attempt_id": None,
        }
        res_enr = self.client.post(base_url + "/operations/enrich", json=enr, headers=_hdr(PRODUCER_A_TOKEN))
        self.assertEqual(res_enr.status_code, 200)

        res_cache = self.client.get(base_url + f"/cache/{digest(ek)}", headers=_hdr(PRODUCER_A_TOKEN))
        self.assertEqual(res_cache.status_code, 200)
        self.assertTrue(res_cache.json()["hit"])

        # Trigger a conflict on the same minute with edited content, then resolve it.
        edited_chat = "01/01/2026, 10:00 - Ana: Edited text\n"
        imp_2 = {
            "base": 2,
            "request_key": "imp-2",
            "source_sha256": digest(edited_chat),
            "projection": PARSER_PROJECTION,
            "observations": [asdict(r) for r in parse_observations(edited_chat)],
        }
        res_imp2 = self.client.post(base_url + "/operations/import", json=imp_2, headers=_hdr(PRODUCER_A_TOKEN))
        self.assertEqual(res_imp2.status_code, 200)
        conflict_id = res_imp2.json()["result"]["conflict_ids"][0]
        res_resolve = self.client.post(
            base_url + "/operations/resolve",
            json={"conflict_id": conflict_id, "base": 3, "action": "new", "message_id": None},
            headers=_hdr(PRODUCER_A_TOKEN),
        )
        self.assertEqual(res_resolve.status_code, 200)
        self.assertEqual(res_resolve.json()["result"]["target"], 4)

        delta_resp = self.client.get(base_url + "/delta?base=0&target=4", headers=_hdr(PRODUCER_A_TOKEN))
        self.assertEqual(delta_resp.status_code, 200)
        self.assertEqual(len(validate_delta(delta_resp.json(), cid, 0, 4)["events"]), 4)

        listed = self.client.get("/v1/conversations", headers=_hdr(PRODUCER_A_TOKEN))
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([c["conversation_id"] for c in listed.json()["conversations"]], [cid])

    def test_cross_conversation_isolation_and_privilege_boundaries(self):
        created = self.client.post(
            "/v1/conversations",
            json={"label": "Producer A Chat", "idempotency_key": "iso-1"},
            headers=_hdr(PRODUCER_A_TOKEN),
        ).json()
        cid_a = created["conversation_id"]

        # Producer B cannot read, import, enrich, or list Producer A's conversation or pre-existing CID.
        self.assertEqual(self.client.get(f"/v1/conversations/{cid_a}/head", headers=_hdr(PRODUCER_B_TOKEN)).status_code, 403)
        self.assertEqual(self.client.get(f"/v1/conversations/{CID}/head", headers=_hdr(PRODUCER_B_TOKEN)).status_code, 403)
        p = proposal(A)
        p.pop("kind")
        self.assertEqual(
            self.client.post(f"/v1/conversations/{cid_a}/operations/import", json=p, headers=_hdr(PRODUCER_B_TOKEN)).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/v1/conversations", headers=_hdr(PRODUCER_B_TOKEN)).json()["conversations"],
            [],
        )

        # Producers and consumers cannot call any admin endpoints.
        for tok in (PRODUCER_A_TOKEN, CONSUMER_TOKEN, LEGACY_TOKEN):
            self.assertEqual(
                self.client.put(
                    f"/v1/admin/conversations/{cid_a}/grants",
                    json={"principal_id": self.prod_b["principal_id"], "permissions": ["read"]},
                    headers=_hdr(tok),
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    "/v1/admin/principals",
                    json={"token_sha256": _sha("nope"), "role": "consumer", "label": "nope"},
                    headers=_hdr(tok),
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    f"/v1/admin/principals/{self.prod_b['principal_id']}/revoke",
                    headers=_hdr(tok),
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.delete(
                    f"/v1/admin/conversations/{cid_a}/grants/{self.prod_a['principal_id']}",
                    headers=_hdr(tok),
                ).status_code,
                403,
            )

        # Consumer cannot create conversations or receive producer permissions even from admin.
        self.assertEqual(
            self.client.post(
                "/v1/conversations",
                json={"label": "Denied", "idempotency_key": "c1"},
                headers=_hdr(CONSUMER_TOKEN),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                f"/v1/admin/conversations/{cid_a}/grants",
                json={"principal_id": self.consumer["principal_id"], "permissions": ["read", "import"]},
                headers=_hdr(ADMIN_TOKEN),
            ).status_code,
            409,
        )

        # Admin grants consumer read+ack; consumer can read and ack (consumer-bound) but not import.
        self.assertEqual(
            self.client.put(
                f"/v1/admin/conversations/{cid_a}/grants",
                json={
                    "principal_id": self.consumer["principal_id"],
                    "permissions": ["read", "ack"],
                    "consumer": "consumer-alpha",
                },
                headers=_hdr(ADMIN_TOKEN),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/v1/conversations/{cid_a}/operations/import", json=p, headers=_hdr(PRODUCER_A_TOKEN)).status_code,
            200,
        )
        self.assertEqual(self.client.get(f"/v1/conversations/{cid_a}/head", headers=_hdr(CONSUMER_TOKEN)).status_code, 200)
        self.assertEqual(
            self.client.post(f"/v1/conversations/{cid_a}/operations/import", json=p, headers=_hdr(CONSUMER_TOKEN)).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"/v1/conversations/{cid_a}/cache/{'0' * 64}", headers=_hdr(CONSUMER_TOKEN)).status_code,
            403,
        )
        delta_sha = self.oracle.delta(cid_a, 0)["sha256"]
        self.assertEqual(
            self.client.post(
                f"/v1/conversations/{cid_a}/operations/ack",
                json={"consumer": "wrong", "base": 0, "target": 1, "sha256": delta_sha},
                headers=_hdr(CONSUMER_TOKEN),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/v1/conversations/{cid_a}/operations/ack",
                json={"consumer": "consumer-alpha", "base": 0, "target": 1, "sha256": delta_sha},
                headers=_hdr(CONSUMER_TOKEN),
            ).status_code,
            200,
        )

        # Grant revocation blocks that conversation while leaving other grants intact.
        created_2 = self.client.post(
            "/v1/conversations",
            json={"label": "Producer A Chat 2", "idempotency_key": "iso-2"},
            headers=_hdr(PRODUCER_A_TOKEN),
        ).json()
        cid_a2 = created_2["conversation_id"]
        self.assertEqual(
            self.client.put(
                f"/v1/admin/conversations/{cid_a2}/grants",
                json={"principal_id": self.consumer["principal_id"], "permissions": ["read"]},
                headers=_hdr(ADMIN_TOKEN),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"/v1/admin/conversations/{cid_a}/grants/{self.consumer['principal_id']}",
                headers=_hdr(ADMIN_TOKEN),
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get(f"/v1/conversations/{cid_a}/head", headers=_hdr(CONSUMER_TOKEN)).status_code, 403)
        self.assertEqual(self.client.get(f"/v1/conversations/{cid_a2}/head", headers=_hdr(CONSUMER_TOKEN)).status_code, 200)

        # Principal revocation immediately rejects subsequent requests.
        self.assertEqual(
            self.client.post(f"/v1/admin/principals/{self.consumer['principal_id']}/revoke", headers=_hdr(ADMIN_TOKEN)).status_code,
            200,
        )
        self.assertEqual(self.client.get(f"/v1/conversations/{cid_a2}/head", headers=_hdr(CONSUMER_TOKEN)).status_code, 403)
        self.assertEqual(self.client.get("/v1/conversations", headers=_hdr(CONSUMER_TOKEN)).status_code, 403)

    def test_legacy_grants_coexistence_and_db_revocation_override(self):
        # Legacy token continues to access its env-granted conversation, but cannot create or call admin.
        self.assertEqual(self.client.get(f"/v1/conversations/{CID}/head", headers=_hdr(LEGACY_TOKEN)).status_code, 200)
        self.assertEqual(
            [c["conversation_id"] for c in self.client.get("/v1/conversations", headers=_hdr(LEGACY_TOKEN)).json()["conversations"]],
            [CID],
        )
        self.assertEqual(
            self.client.post(
                "/v1/conversations",
                json={"label": "Legacy Cannot Create", "idempotency_key": "l1"},
                headers=_hdr(LEGACY_TOKEN),
            ).status_code,
            403,
        )

        # Registering and revoking the same token hash in DB strictly overrides the legacy env grant.
        legacy_p = self.client.post(
            "/v1/admin/principals",
            json={"token_sha256": _sha(LEGACY_TOKEN), "role": "producer", "label": "legacy-migrated"},
            headers=_hdr(ADMIN_TOKEN),
        )
        self.assertEqual(legacy_p.status_code, 201)
        self.assertEqual(self.client.get(f"/v1/conversations/{CID}/head", headers=_hdr(LEGACY_TOKEN)).status_code, 200)
        self.assertEqual(
            self.client.post(f"/v1/admin/principals/{legacy_p.json()['principal_id']}/revoke", headers=_hdr(ADMIN_TOKEN)).status_code,
            200,
        )
        self.assertEqual(self.client.get(f"/v1/conversations/{CID}/head", headers=_hdr(LEGACY_TOKEN)).status_code, 403)


@unittest.skipUnless(os.environ.get("MAS_DATA_HUB_TEST_DSN"), "explicit disposable PostgreSQL test DSN required")
class PostgresAuthProvisioningTests(PostgresFixture):
    @unittest.skipUnless(HAS_API, "FastAPI/httpx required for live HTTP integration")
    def test_db_only_client_http_roundtrip_and_concurrent_idempotency(self):
        import uvicorn
        from whatsapp_transcriber.data_hub.conversation_sync_api import create_app

        producer = self.store.create_principal(_sha(PRODUCER_A_TOKEN), "producer", "pg-producer")
        other_prod = self.store.create_principal(_sha(PRODUCER_B_TOKEN), "producer", "pg-producer-b")
        consumer = self.store.create_principal(
            _sha(CONSUMER_TOKEN), "consumer", "pg-consumer", consumer="consumer-beta"
        )
        self.store.create_principal(_sha(ADMIN_TOKEN), "admin", "pg-admin")

        # Pure DB auth: zero MAS_DATA_HUB_GRANTS_JSON entries.
        app = create_app(self.store, ())
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(server.started)

            endpoint = f"http://127.0.0.1:{port}"
            p_client = Client(endpoint, PRODUCER_A_TOKEN)
            b_client = Client(endpoint, PRODUCER_B_TOKEN)
            c_client = Client(endpoint, CONSUMER_TOKEN)

            # Concurrent idempotent creates converge to one conversation UUID.
            def _create(_):
                return p_client.create_conversation(
                    "Concurrent Synthetic Chat",
                    "concurrent-key-1",
                    metadata={"source": "synthetic"},
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_create, range(4)))
            cids = {r["conversation_id"] for r in results}
            self.assertEqual(len(cids), 1)
            self.assertEqual(sum(1 for r in results if r["created"]), 1)
            cid = next(iter(cids))

            # Verify producer A immediate full cycle via Client.
            self.assertEqual(p_client.head(cid), 0)
            with tempfile.TemporaryDirectory() as td:
                chat = Path(td) / "_chat.txt"
                chat.write_text(AUDIO_CHAT, encoding="utf-8")
                (Path(td) / "AUD-1.opus").write_bytes(b"synthetic-audio")
                pending = prepare(cid, 0, chat, Path(td))
                rec = p_client.submit(pending)
                self.assertEqual(rec["target"], 1)
                mid = rec["new_ids"][0]
                file_sha = pending["operation"]["observations"][0]["attachment_sha256"]
                ek = extraction_key(cid, file_sha, "stt")
                self.assertIsNone(p_client.cache(cid, ek))
                enr_rec = p_client.enrich(
                    cid,
                    {
                        "request_key": "pg-enr-1",
                        "base": 1,
                        "message_id": mid,
                        "message_revision": 1,
                        "extraction_key": ek,
                        "result": normalize_native("stt", native_audio("PG transcript.")),
                        "attempt_id": None,
                    },
                )
                self.assertTrue(enr_rec["linked"])
                self.assertIsNotNone(p_client.cache(cid, ek))
                d = p_client.delta(cid, 0, 2)
                self.assertEqual(len(validate_delta(d, cid, 0, 2)["events"]), 2)

            self.assertEqual([x["conversation_id"] for x in p_client.list_conversations()], [cid])
            self.assertEqual(b_client.list_conversations(), [])
            with self.assertRaises(RuntimeError):
                b_client.head(cid)
            with self.assertRaises(RuntimeError):
                c_client.create_conversation("Denied", "c-denied")

            # Admin grants consumer read, verifies access, then revokes principal.
            self.store.grant_conversation(consumer["principal_id"], cid, ["read"])
            self.assertEqual(c_client.head(cid), 2)
            self.assertEqual(other_prod["role"], "producer")
            self.assertEqual(producer["role"], "producer")
            self.store.revoke_principal(consumer["principal_id"])
            with self.assertRaises(RuntimeError):
                c_client.head(cid)
        finally:
            server.should_exit = True
            thread.join(10)
            sock.close()
        self.assertFalse(thread.is_alive())

    def test_migrate_auth_v2_sql_idempotent_on_phase1_schema(self):
        import psycopg
        from psycopg import sql

        schema = "auth_mig_" + uuid4().hex[:12]
        full_sql = (Path(__file__).resolve().parents[2] / "deploy" / "data-hub" / "postgres_schema.sql").read_text(encoding="utf-8")
        # Truncate before Phase 2 marker to simulate an existing Phase-1-only schema.
        phase1_sql = full_sql.split("-- Phase 2:")[0]
        mig_sql = (Path(__file__).resolve().parents[2] / "deploy" / "data-hub" / "migrate_auth_v2.sql").read_text(encoding="utf-8")
        mig_sql_no_tx = mig_sql.replace("BEGIN;", "").replace("COMMIT;", "")

        with psycopg.connect(self.dsn) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(schema)))
            conn.execute(phase1_sql)
        try:
            store = PostgresJournal(self.dsn, schema)
            self.addCleanup(store.close)
            store.apply(CID, proposal(A))
            self.assertEqual(store.head(CID), 1)

            with psycopg.connect(self.dsn) as conn:
                conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(schema)))
                conn.execute(mig_sql_no_tx)
                conn.execute(mig_sql_no_tx)

            self.assertTrue(store.ready())
            self.assertEqual(store.head(CID), 1)
            p = store.create_principal(_sha(PRODUCER_A_TOKEN), "producer", "migrated-producer")
            conv = store.create_conversation(p["principal_id"], "Post-migration chat", "post-mig-1")
            self.assertTrue(conv["created"])
            self.assertIsNotNone(store.authorize_db_grant(p["principal_id"], conv["conversation_id"], "import"))
            # Pre-existing conversation remains ungranted until explicit grant.
            self.assertIsNone(store.authorize_db_grant(p["principal_id"], CID, "read"))
        finally:
            with psycopg.connect(self.dsn) as conn:
                conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))

    def test_auth_admin_cli_and_legacy_import_no_secret_leak(self):
        secret_tok = "super-secret-synthetic-producer-tok"
        legacy_secret = "super-secret-legacy-reader-tok"
        legacy_json = json.dumps(
            [
                {
                    "conversation_id": CID,
                    "token_sha256": _sha(legacy_secret),
                    "permissions": ["read"],
                }
            ]
        )

        def run_cli(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                auth_admin.main(list(args), journal=self.store)
            raw = out.getvalue()
            self.assertNotIn(secret_tok, raw)
            self.assertNotIn(legacy_secret, raw)
            return json.loads(raw)

        with patch.dict(
            os.environ,
            {
                "TEST_PROD_TOK": secret_tok,
                "MAS_DATA_HUB_GRANTS_JSON": legacy_json,
            },
            clear=False,
        ):
            created = run_cli(
                "create-principal",
                "--role",
                "producer",
                "--label",
                "cli-producer",
                "--token-env",
                "TEST_PROD_TOK",
            )
            self.assertTrue(created["created"])
            pid = created["principal_id"]

            granted = run_cli(
                "grant",
                "--principal-id",
                pid,
                "--conversation",
                CID,
                "--permissions",
                "read,import",
            )
            self.assertEqual(granted["permissions"], ["import", "read"])

            principals = run_cli("list-principals")["principals"]
            self.assertEqual(len(principals), 1)
            grants = run_cli("list-grants", "--conversation", CID)["grants"]
            self.assertEqual(len(grants), 1)

            rev_g = run_cli("revoke-grant", "--principal-id", pid, "--conversation", CID)
            self.assertTrue(rev_g["revoked"])

            rev_p = run_cli("revoke-principal", "--principal-id", pid)
            self.assertFalse(rev_p["active"])

            imported = run_cli("import-legacy-grants", "--grants-env", "MAS_DATA_HUB_GRANTS_JSON")
            self.assertEqual(len(imported["principals"]), 1)
            self.assertEqual(imported["principals"][0]["role"], "consumer")
            self.assertEqual(imported["grants"][0]["permissions"], ["read"])


if __name__ == "__main__":
    unittest.main()
