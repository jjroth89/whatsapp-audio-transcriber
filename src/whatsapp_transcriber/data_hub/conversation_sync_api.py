"""Micélio Data Hub — Conversation Sync FastAPI service.

No upload routes or raw file access. Only derived text, provenance, timings,
page metadata, and content digests enter this API boundary.
"""
from __future__ import annotations

import hmac
import json
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from whatsapp_transcriber.data_hub.delta_artifact import render_markdown
from whatsapp_transcriber.data_hub.postgres_journal import (
    CONSUMER_ALLOWED_PERMISSIONS,
    MAX_BODY,
    PostgresJournal,
    hash_value,
)


@dataclass(frozen=True)
class Grant:
    token_sha256: str
    conversation_id: str
    permissions: frozenset[str]
    consumer: str | None = None


def grants_from_json(raw: str) -> tuple[Grant, ...]:
    items = json.loads(raw)
    if not isinstance(items, list) or not items:
        raise ValueError("explicit grants required")
    grants: list[Grant] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if (
            not isinstance(item, dict)
            or not {"token_sha256", "conversation_id", "permissions"} <= item.keys()
            or item.keys() - {"token_sha256", "conversation_id", "permissions", "consumer"}
        ):
            raise ValueError("invalid grant")
        token_hash = hash_value(item["token_sha256"])
        cid = str(UUID(item["conversation_id"]))
        permissions = item["permissions"]
        if (
            type(permissions) is not list
            or not permissions
            or any(type(p) is not str for p in permissions)
        ):
            raise ValueError("invalid permissions")
        perms = frozenset(permissions)
        if not perms <= {"read", "import", "resolve", "ack", "enrich", "cache"}:
            raise ValueError("unknown permission")
        consumer = item.get("consumer")
        if "ack" in perms and (type(consumer) is not str or not consumer.strip()):
            raise ValueError("ack grant requires bound consumer")
        if (token_hash, cid) in seen:
            raise ValueError("duplicate token scope")
        seen.add((token_hash, cid))
        grants.append(Grant(token_hash, cid, perms, consumer))
    return tuple(grants)


def _pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate JSON key")
        result[k] = v
    return result


def _constant(_):
    raise ValueError("nonfinite JSON value")


async def _body(request: Request) -> dict:
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(415, "JSON text only")
    if request.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(415, "compressed requests not accepted")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "request too large")
        data.extend(chunk)
    try:
        value = json.loads(
            data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant
        )
        if type(value) is not dict:
            raise ValueError("object required")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "invalid JSON") from None


def create_app(journal, grants=()) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        if hasattr(journal, "open"):
            await run_in_threadpool(journal.open)
        try:
            yield
        finally:
            if hasattr(journal, "close"):
                await run_in_threadpool(journal.close)

    app = FastAPI(
        title="Micélio Data Hub — Conversation Sync",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    grants = tuple(grants)
    has_db_auth = hasattr(journal, "authenticate_principal")
    if not grants and not has_db_auth:
        raise ValueError("explicit grants required")

    def _extract_bearer_digest(request: Request) -> str:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or not 1 <= len(auth[7:]) <= 4096:
            raise HTTPException(401, "bearer required")
        return sha256(auth[7:].encode("utf-8")).hexdigest()

    def _match_legacy_grant(token_digest: str, cid: str, permission: str) -> Grant | None:
        for grant in grants:
            if (
                hmac.compare_digest(grant.token_sha256, token_digest)
                and grant.conversation_id == cid
                and permission in grant.permissions
            ):
                return grant
        return None

    async def call(fn, *args):
        try:
            return await run_in_threadpool(fn, *args)
        except PermissionError:
            raise HTTPException(403, "scope denied") from None
        except (ValueError, TypeError, KeyError, OverflowError):
            # Never reflect corpus text, token, SQL errors or input details.
            raise HTTPException(409, "invalid operation or revision conflict") from None
        except Exception:
            raise HTTPException(503, "conversation sync service unavailable") from None

    async def authenticate_principal(request: Request) -> tuple[str, dict | None]:
        token_digest = _extract_bearer_digest(request)
        principal = None
        if has_db_auth:
            principal = await call(journal.authenticate_principal, token_digest)
            # DB revocation strictly overrides any legacy MAS_DATA_HUB_GRANTS_JSON entry.
            if principal is not None and not principal.get("active", False):
                raise HTTPException(403, "principal revoked")
        return token_digest, principal

    async def authorize_role(request: Request, allowed_roles: tuple[str, ...]) -> dict:
        _, principal = await authenticate_principal(request)
        if principal is None or principal.get("role") not in allowed_roles:
            raise HTTPException(403, "scope denied")
        return principal

    async def authorize(request: Request, cid: str, permission: str):
        try:
            cid = str(UUID(cid))
        except ValueError:
            raise HTTPException(404, "unknown conversation") from None
        token_digest, principal = await authenticate_principal(request)
        if principal is not None and hasattr(journal, "authorize_db_grant"):
            db_grant = await call(
                journal.authorize_db_grant, principal["principal_id"], cid, permission
            )
            if db_grant is not None:
                return cid, Grant(
                    token_sha256=token_digest,
                    conversation_id=cid,
                    permissions=frozenset(db_grant["permissions"]),
                    consumer=db_grant.get("consumer"),
                )
        if (
            principal is not None
            and principal.get("role") == "consumer"
            and permission not in CONSUMER_ALLOWED_PERMISSIONS
        ):
            raise HTTPException(403, "scope denied")
        legacy_grant = _match_legacy_grant(token_digest, cid, permission)
        if legacy_grant is not None:
            return cid, legacy_grant
        raise HTTPException(403, "scope denied")

    @app.get("/health")
    async def health():
        # Liveness only, not database readiness.
        return {"status": "alive"}

    @app.get("/ready")
    async def ready():
        if await call(journal.ready) is not True:
            raise HTTPException(503, "conversation sync service unavailable")
        return {"status": "ready"}

    @app.post("/v1/conversations")
    async def create_conversation(request: Request):
        principal = await authorize_role(request, ("producer", "admin"))
        data = await _body(request)
        if data.keys() - {"label", "idempotency_key", "metadata"}:
            raise HTTPException(400, "unexpected conversation field")
        header_key = request.headers.get("idempotency-key")
        body_key = data.get("idempotency_key")
        if header_key is not None and body_key is not None and header_key != body_key:
            raise HTTPException(400, "conflicting idempotency key")
        idempotency_key = body_key if body_key is not None else header_key
        if "label" not in data or idempotency_key is None:
            raise HTTPException(400, "label and idempotency_key required")
        result = await call(
            journal.create_conversation,
            principal["principal_id"],
            data["label"],
            idempotency_key,
            data.get("metadata"),
        )
        return JSONResponse(
            result,
            status_code=201 if result.get("created") else 200,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/v1/conversations")
    async def list_conversations(request: Request):
        token_digest, principal = await authenticate_principal(request)
        legacy_cids = tuple(
            dict.fromkeys(
                grant.conversation_id
                for grant in grants
                if hmac.compare_digest(grant.token_sha256, token_digest)
                and "read" in grant.permissions
            )
        )
        if principal is None and not legacy_cids:
            raise HTTPException(403, "scope denied")
        if hasattr(journal, "list_conversations_for_principal"):
            items = await call(
                journal.list_conversations_for_principal,
                principal["principal_id"] if principal is not None else None,
                legacy_cids,
            )
        else:
            items = []
            for cid in sorted(legacy_cids):
                rev = await call(journal.head, cid)
                items.append(
                    {
                        "conversation_id": cid,
                        "label": None,
                        "owner_principal_id": None,
                        "metadata": {},
                        "created_at": None,
                        "revision": rev,
                        "permissions": ["read"],
                        "source": "legacy",
                    }
                )
        return JSONResponse(
            {"conversations": items}, headers={"Cache-Control": "no-store"}
        )

    @app.post("/v1/admin/principals")
    async def admin_create_principal(request: Request):
        await authorize_role(request, ("admin",))
        data = await _body(request)
        allowed = {"token_sha256", "role", "label", "consumer", "metadata", "principal_id"}
        if data.keys() - allowed or not {"token_sha256", "role", "label"} <= data.keys():
            raise HTTPException(400, "invalid principal fields")
        result = await call(
            lambda: journal.create_principal(
                data["token_sha256"],
                data["role"],
                data["label"],
                consumer=data.get("consumer"),
                metadata=data.get("metadata"),
                principal_id=data.get("principal_id"),
            )
        )
        return JSONResponse(
            result,
            status_code=201 if result.get("created") else 200,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/v1/admin/principals/{principal_id}/revoke")
    async def admin_revoke_principal(principal_id: str, request: Request):
        await authorize_role(request, ("admin",))
        try:
            principal_id = str(UUID(principal_id))
        except ValueError:
            raise HTTPException(404, "unknown principal") from None
        result = await call(journal.revoke_principal, principal_id)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.put("/v1/admin/conversations/{cid}/grants")
    async def admin_grant_conversation(cid: str, request: Request):
        admin = await authorize_role(request, ("admin",))
        try:
            cid = str(UUID(cid))
        except ValueError:
            raise HTTPException(404, "unknown conversation") from None
        data = await _body(request)
        if data.keys() - {"principal_id", "permissions", "consumer"} or not {
            "principal_id",
            "permissions",
        } <= data.keys():
            raise HTTPException(400, "invalid grant fields")
        result = await call(
            lambda: journal.grant_conversation(
                data["principal_id"],
                cid,
                data["permissions"],
                consumer=data.get("consumer"),
                granted_by_principal_id=admin["principal_id"],
            )
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.delete("/v1/admin/conversations/{cid}/grants/{principal_id}")
    async def admin_revoke_grant(cid: str, principal_id: str, request: Request):
        await authorize_role(request, ("admin",))
        try:
            cid = str(UUID(cid))
            principal_id = str(UUID(principal_id))
        except ValueError:
            raise HTTPException(404, "unknown conversation or principal") from None
        result = await call(journal.revoke_grant, principal_id, cid)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/v1/conversations/{cid}/messages/{mid}")
    async def history(cid: str, mid: str, request: Request):
        cid, _ = await authorize(request, cid, "read")
        result = await call(journal.history, cid, mid)
        if result is None:
            raise HTTPException(404, "message not found")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/v1/conversations/{cid}/operations/{kind}")
    async def operation(cid: str, kind: str, request: Request):
        if kind not in ("import", "resolve", "ack", "enrich"):
            raise HTTPException(404, "unknown operation")
        cid, grant = await authorize(request, cid, kind)
        data = await _body(request)
        if "kind" in data:
            raise HTTPException(400, "kind is determined by route")
        if kind == "ack" and data.get("consumer") != grant.consumer:
            raise HTTPException(403, "consumer scope denied")
        data["kind"] = kind
        result = await call(journal.apply, cid, data)
        return JSONResponse({"result": result}, headers={"Cache-Control": "no-store"})

    @app.get("/v1/conversations/{cid}/cache/{key_sha256}")
    async def cache(cid: str, key_sha256: str, request: Request):
        cid, _ = await authorize(request, cid, "cache")
        result = await call(journal.cache_lookup, cid, key_sha256)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/v1/conversations/{cid}/head")
    async def head(cid: str, request: Request):
        cid, _ = await authorize(request, cid, "read")
        latest = await call(journal.head, cid)
        return JSONResponse(
            {"conversation_id": cid, "revision": latest},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/v1/conversations/{cid}/delta")
    async def delta(
        cid: str,
        request: Request,
        base: int,
        target: int | None = None,
        format: str = "json",
        after_sequence: int | None = None,
        limit: int | None = None,
    ):
        cid, _ = await authorize(request, cid, "read")
        if format not in ("json", "markdown"):
            raise HTTPException(400, "unknown format")
        if after_sequence is not None or limit is not None:
            if format != "json":
                raise HTTPException(
                    400, "paged delta requires JSON; render verified pages locally"
                )
            result = await call(
                journal.delta_page,
                cid,
                base,
                target,
                0 if after_sequence is None else after_sequence,
                1000 if limit is None else limit,
            )
            return JSONResponse(
                result,
                headers={
                    "Cache-Control": "no-store",
                    "X-WAT-Delta-SHA256": result["range_sha256"],
                },
            )
        result = await call(journal.delta, cid, base, target)
        headers = {"Cache-Control": "no-store", "X-WAT-Delta-SHA256": result["sha256"]}
        if format == "markdown":
            return Response(
                render_markdown(result), media_type="text/markdown", headers=headers
            )
        return JSONResponse(result, headers=headers)

    return app


def app_from_env() -> FastAPI:
    # No default database or token. DB grants may coexist with legacy env grants during migration.
    raw_grants = os.environ.get("MAS_DATA_HUB_GRANTS_JSON", "").strip()
    grants = grants_from_json(raw_grants) if raw_grants else ()
    return create_app(
        PostgresJournal(
            os.environ["MAS_DATA_HUB_DATABASE_DSN"],
            os.environ.get("MAS_DATA_HUB_DB_SCHEMA", "conversation_sync"),
        ),
        grants,
    )
