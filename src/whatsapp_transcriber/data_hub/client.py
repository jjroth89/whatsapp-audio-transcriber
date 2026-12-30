"""Local-only Micélio Data Hub Conversation Sync HTTP client.

No original-file upload capability. Prepare writes a replayable text/metadata
proposal. Submit sends only that JSON. Fetch writes digest-verified delta JSON
and Markdown. Keep pending files until a commit receipt is verified; no
automatic paid inference, no implicit consumer acknowledgment.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from whatsapp_transcriber.data_hub.delta_artifact import (
    RangeVerifier,
    render_markdown,
    render_page,
    validate_delta,
)
from whatsapp_transcriber.data_hub.native_extraction import (
    normalize_key,
    normalize_result,
)
from whatsapp_transcriber.data_hub.postgres_journal import (
    MAX_BODY,
    canonical,
    digest,
    normalized_operation,
)
from whatsapp_transcriber.data_hub.windowed_reconciliation import (
    PARSER_PROJECTION,
    parse_observations,
    parse_observations_with_metadata,
)

MAX_RESPONSE = 64 * 1024 * 1024


def sha256_file(path: Path | str) -> str:
    path = Path(path)
    h = hashlib.sha256()
    with path.open("rb") as f:
        before = os.fstat(f.fileno())
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
        after = os.fstat(f.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("attachment changed during hashing")
    return h.hexdigest()


def prepare_with_metadata(
    conversation_id: str,
    base: int,
    chat: Path | str,
    media_dir: Path | str | None,
    *,
    date_order: str | None = None,
) -> tuple[dict, dict]:
    cid = str(UUID(conversation_id))
    chat = Path(chat)
    if chat.stat().st_size > MAX_BODY:
        raise ValueError("source exceeds bounded sync limit")
    raw = chat.read_bytes()
    if len(raw) > MAX_BODY:
        raise ValueError("source exceeds bounded sync limit")
    # Strict decoding avoids silently replacing undecodable source bytes.
    text = raw.decode("utf-8-sig")
    parsed, _ = parse_observations_with_metadata(text, date_order=date_order)
    hashes = {}
    if media_dir is not None:
        root = Path(media_dir).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("media root must be a directory")
        for row in parsed:
            name = row.attachment_filename
            if not name:
                continue
            if (
                name in (".", "..")
                or Path(name).name != name
                or "/" in name
                or "\\" in name
                or ":" in name
            ):
                raise ValueError("unsafe attachment basename")
            path = root / name
            if path.is_symlink():
                raise ValueError("attachment symlink not accepted")
            if path.is_file():
                if path.resolve().parent != root:
                    raise ValueError("attachment outside media root")
                hashes[row.ordinal] = sha256_file(path)
    obs_rows, metadata = parse_observations_with_metadata(
        text, hashes, date_order=date_order
    )
    rows = [asdict(row) for row in obs_rows]
    body = {
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "projection": PARSER_PROJECTION,
        "observations": rows,
    }
    op = normalized_operation(
        {"kind": "import", "base": base, "request_key": digest(body), **body}
    )
    op.pop("kind")
    return {"conversation_id": cid, "operation": op}, metadata


def prepare(
    conversation_id: str,
    base: int,
    chat: Path | str,
    media_dir: Path | str | None,
    *,
    date_order: str | None = None,
) -> dict:
    pending, _ = prepare_with_metadata(
        conversation_id, base, chat, media_dir, date_order=date_order
    )
    return pending


def write_once(path: Path | str, text: str) -> None:
    path = Path(path)
    data = text.encode("utf-8")
    try:
        with path.open("xb") as f:
            f.write(data)
    except FileExistsError:
        if path.read_bytes() != data:
            raise ValueError("output exists with different bytes")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(
        self,
        endpoint: str,
        token: str,
        *,
        access_client_id: str | None = None,
        access_client_secret: str | None = None,
    ):
        url = urlsplit(endpoint)
        if (
            (
                url.scheme != "https"
                and not (
                    url.scheme == "http"
                    and url.hostname in ("localhost", "127.0.0.1", "::1")
                )
            )
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("HTTPS required except explicit loopback test endpoint")
        if not token or "\n" in token or "\r" in token:
            raise ValueError("missing or invalid token")
        if (access_client_id is None) != (access_client_secret is None):
            raise ValueError("both Access credentials required")
        if access_client_id is not None:
            if url.scheme != "https":
                raise ValueError("Access credentials require HTTPS")
            for value in (access_client_id, access_client_secret):
                if (
                    not value
                    or len(value) > 4096
                    or any(not 33 <= ord(ch) <= 126 for ch in value)
                ):
                    raise ValueError("invalid Access credential")
        self._access_headers = (
            {}
            if access_client_id is None
            else {
                "CF-Access-Client-Id": access_client_id,
                "CF-Access-Client-Secret": access_client_secret,
            }
        )
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.opener = build_opener(NoRedirect())

    @classmethod
    def from_env(cls) -> "Client":
        return cls(
            os.environ["MAS_DATA_HUB_URL"],
            os.environ["MAS_DATA_HUB_TOKEN"],
            access_client_id=os.environ.get("MAS_DATA_HUB_CF_ACCESS_CLIENT_ID"),
            access_client_secret=os.environ.get("MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET"),
        )

    def _request_path(
        self,
        path: str,
        *,
        method: str | None = None,
        payload=None,
        ok_statuses: tuple[int, ...] = (200,),
    ):
        url = self.endpoint + path
        body = None if payload is None else canonical(payload).encode("utf-8")
        if body is not None and len(body) > MAX_BODY:
            raise ValueError("request exceeds bound")
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
            **self._access_headers,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = Request(url, data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=60) as response:
                if (
                    response.status not in ok_statuses
                    or response.headers.get_content_type() != "application/json"
                ):
                    raise ValueError("unexpected Data Hub response")
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE:
                    raise ValueError("response exceeds bound")
                return json.loads(data)
        except HTTPError as exc:
            # Never log remote bodies, token, or content. Keep pending files.
            raise RuntimeError(f"Data Hub request rejected (HTTP {exc.code})") from None

    def request(self, cid: str, suffix: str, payload=None):
        cid = str(UUID(cid))
        return self._request_path(
            "/v1/conversations/" + cid + "/" + suffix,
            payload=payload,
        )

    def create_conversation(
        self,
        label: str,
        idempotency_key: str,
        *,
        metadata: dict | None = None,
    ) -> dict:
        if type(label) is not str or not label.strip() or len(label.strip()) > 256:
            raise ValueError("invalid label")
        if (
            type(idempotency_key) is not str
            or not idempotency_key.strip()
            or len(idempotency_key) > 256
        ):
            raise ValueError("invalid idempotency_key")
        payload: dict = {
            "label": label.strip(),
            "idempotency_key": idempotency_key,
        }
        if metadata is not None:
            if type(metadata) is not dict:
                raise ValueError("metadata must be an object")
            payload["metadata"] = metadata
        result = self._request_path(
            "/v1/conversations",
            method="POST",
            payload=payload,
            ok_statuses=(200, 201),
        )
        required = {
            "conversation_id",
            "label",
            "owner_principal_id",
            "idempotency_key",
            "metadata",
            "created_at",
            "permissions",
            "created",
        }
        if type(result) is not dict or not required <= result.keys():
            raise ValueError("invalid create conversation receipt")
        str(UUID(result["conversation_id"]))
        str(UUID(result["owner_principal_id"]))
        if (
            type(result["label"]) is not str
            or type(result["idempotency_key"]) is not str
            or type(result["metadata"]) is not dict
            or type(result["created_at"]) is not str
            or type(result["permissions"]) is not list
            or any(type(p) is not str for p in result["permissions"])
            or type(result["created"]) is not bool
        ):
            raise ValueError("invalid create conversation receipt")
        return result

    def list_conversations(self) -> list[dict]:
        value = self._request_path("/v1/conversations", method="GET")
        if (
            type(value) is not dict
            or type(value.get("conversations")) is not list
        ):
            raise ValueError("invalid conversation list response")
        return value["conversations"]

    def head(self, cid: str) -> int:
        cid = str(UUID(cid))
        value = self.request(cid, "head")
        if (
            value.get("conversation_id") != cid
            or type(value.get("revision")) is not int
            or value["revision"] < 0
        ):
            raise ValueError("invalid head receipt")
        return value["revision"]

    def submit(self, pending: dict) -> dict:
        if type(pending) is not dict or set(pending) != {"conversation_id", "operation"}:
            raise ValueError("invalid pending proposal")
        cid = str(UUID(pending["conversation_id"]))
        op = pending["operation"]
        if "kind" in op:
            raise ValueError("unexpected operation kind")
        normalized_operation({"kind": "import", **op})
        expected = digest(
            {
                "conversation_id": cid,
                "projection": op["projection"],
                "observations": op["observations"],
            }
        )
        result = self.request(cid, "operations/import", op).get("result")
        if (
            type(result) is not dict
            or set(result)
            != {
                "import_id",
                "base",
                "target",
                "new_ids",
                "matches",
                "conflict_ids",
                "accepted",
            }
            or result["import_id"] != expected
            or type(result["base"]) is not int
            or type(result["target"]) is not int
            or not 0 <= result["base"] < result["target"]
            or any(
                type(result[k]) is not list
                for k in ("new_ids", "matches", "conflict_ids")
            )
            or sum(
                len(result[k]) for k in ("new_ids", "matches", "conflict_ids")
            )
            != len(op["observations"])
        ):
            raise ValueError("commit receipt not verified")
        if type(result["accepted"]) is not list:
            raise ValueError("missing accepted occurrence map")
        accepted = result["accepted"]
        if len(accepted) != len(result["new_ids"]) + len(result["matches"]):
            raise ValueError("accepted occurrence count mismatch")
        seen = set()
        accepted_ids = set()
        for row in accepted:
            if (
                type(row) is not list
                or len(row) != 3
                or type(row[0]) is not int
                or not 1 <= row[0] <= len(op["observations"])
                or row[0] in seen
                or type(row[2]) is not int
                or row[2] < 1
            ):
                raise ValueError("invalid accepted occurrence")
            seen.add(row[0])
            accepted_ids.add(str(UUID(row[1])))
        if accepted_ids != set(result["new_ids"]) | {r[1] for r in result["matches"]}:
            raise ValueError("accepted identity mismatch")
        return result

    def cache(self, cid: str, extraction_key: dict) -> dict | None:
        k = normalize_key(extraction_key)
        if k["scope"] != str(UUID(cid)):
            raise ValueError("cache scope mismatch")
        ksha = digest(k)
        value = self.request(cid, "cache/" + ksha)
        if (
            type(value) is not dict
            or set(value) != {"hit", "attempt"}
            or type(value["hit"]) is not bool
        ):
            raise ValueError("invalid cache reply")
        if not value["hit"]:
            if value["attempt"] is not None:
                raise ValueError("invalid cache miss")
            return None
        rec = value["attempt"]
        if type(rec) is not dict or set(rec) != {
            "attempt_id",
            "key_sha256",
            "key",
            "result",
        }:
            raise ValueError("invalid cache attempt")
        str(UUID(rec["attempt_id"]))
        if (
            rec["key"] != k
            or rec["key_sha256"] != ksha
            or normalize_result(k["kind"], rec["result"])["status"] != "success"
        ):
            raise ValueError("incompatible cache hit")
        return rec

    def enrich(self, cid: str, op: dict) -> dict:
        normalized_operation({"kind": "enrich", **op})
        result = self.request(cid, "operations/enrich", op).get("result")
        if (
            type(result) is not dict
            or set(result)
            != {
                "message_id",
                "message_revision",
                "attempt_id",
                "key_sha256",
                "status",
                "target",
                "linked",
            }
            or result["message_id"] != op["message_id"]
            or result["message_revision"] != op["message_revision"]
            or result["key_sha256"] != digest(op["extraction_key"])
            or result["status"] not in ("success", "partial", "failed")
            or type(result["target"]) is not int
            or type(result["linked"]) is not bool
        ):
            raise ValueError("enrichment receipt not verified")
        str(UUID(result["attempt_id"]))
        if op["attempt_id"] is not None and result["attempt_id"] != op["attempt_id"]:
            raise ValueError("unexpected attempt identity")
        if op["result"] is not None and result["status"] != op["result"]["status"]:
            raise ValueError("unexpected extraction status")
        return result

    def fetch_pages(
        self, cid: str, base: int, target: int | None, output_dir: Path | str, limit: int = 1000
    ) -> dict:
        """Write verified individual pages; publish range manifest only after full digest validation."""
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        with RangeVerifier(cid, base, target) as verifier:
            page_number = 0
            while not verifier.final:
                args = {"base": base, "after_sequence": verifier.after, "limit": limit}
                if verifier.target is not None:
                    args["target"] = verifier.target
                page = self.request(cid, "delta?" + urlencode(args))
                verifier.accept(page)
                page_number += 1
                stem = f"page-{page_number:06d}"
                write_once(output_dir / (stem + ".json"), canonical(page))
                write_once(output_dir / (stem + ".md"), render_page(page))
            manifest = {
                **verifier.finish(),
                "page_count": page_number,
                "acknowledged": False,
            }
            write_once(output_dir / "range-manifest.json", canonical(manifest))
            return manifest

    def delta(self, cid: str, base: int, target: int | None = None) -> dict:
        args = {"base": base}
        if target is not None:
            args["target"] = target
        result = self.request(cid, "delta?" + urlencode(args))
        validate_delta(result, cid, base, target)
        return result
