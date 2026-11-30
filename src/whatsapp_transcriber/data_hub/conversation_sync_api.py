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


def create_app(journal, grants) -> FastAPI:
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
    if not grants:
        raise ValueError("explicit grants required")

    def authorize(request: Request, cid: str, permission: str):
        try:
            cid = str(UUID(cid))
        except ValueError:
            raise HTTPException(404, "unknown conversation") from None
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or not 1 <= len(auth[7:]) <= 4096:
            raise HTTPException(401, "bearer required")
        digest = sha256(auth[7:].encode("utf-8")).hexdigest()
        for grant in grants:
            if (
                hmac.compare_digest(grant.token_sha256, digest)
                and grant.conversation_id == cid
                and permission in grant.permissions
            ):
                return cid, grant
        raise HTTPException(403, "scope denied")

    async def call(fn, *args):
        try:
            return await run_in_threadpool(fn, *args)
        except (ValueError, TypeError, KeyError, OverflowError):
            # Never reflect corpus text, token, SQL errors or input details.
            raise HTTPException(409, "invalid operation or revision conflict") from None
        except Exception:
            raise HTTPException(503, "conversation sync service unavailable") from None

    @app.get("/health")
    async def health():
        # Liveness only, not database readiness.
        return {"status": "alive"}

    @app.get("/ready")
    async def ready():
        if await call(journal.ready) is not True:
            raise HTTPException(503, "conversation sync service unavailable")
        return {"status": "ready"}

    @app.get("/v1/conversations/{cid}/messages/{mid}")
    async def history(cid: str, mid: str, request: Request):
        cid, _ = authorize(request, cid, "read")
        result = await call(journal.history, cid, mid)
        if result is None:
            raise HTTPException(404, "message not found")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/v1/conversations/{cid}/operations/{kind}")
    async def operation(cid: str, kind: str, request: Request):
        if kind not in ("import", "resolve", "ack", "enrich"):
            raise HTTPException(404, "unknown operation")
        cid, grant = authorize(request, cid, kind)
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
        cid, _ = authorize(request, cid, "cache")
        result = await call(journal.cache_lookup, cid, key_sha256)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/v1/conversations/{cid}/head")
    async def head(cid: str, request: Request):
        cid, _ = authorize(request, cid, "read")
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
        cid, _ = authorize(request, cid, "read")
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
    # No default database, token, or scope. Provisioning remains explicit.
    return create_app(
        PostgresJournal(
            os.environ["MAS_DATA_HUB_DATABASE_DSN"],
            os.environ.get("MAS_DATA_HUB_DB_SCHEMA", "conversation_sync"),
        ),
        grants_from_json(os.environ["MAS_DATA_HUB_GRANTS_JSON"]),
    )
