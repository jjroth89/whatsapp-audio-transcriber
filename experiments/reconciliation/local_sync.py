"""Local-only WAT incremental client. No original-file upload capability.

Prepare writes a replayable text/metadata proposal. Submit sends only that JSON.
Fetch writes digest-verified delta JSON and Markdown. Keep pending files until
a commit receipt is verified; no automatic paid inference, no implicit ack.
"""
import argparse
import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from uuid import UUID

from windowed_reconciliation import parse_observations, PARSER_PROJECTION
from postgres_journal import canonical, digest, normalized_operation, MAX_BODY
from delta_artifact import validate_delta, render_markdown

MAX_RESPONSE = 64 * 1024 * 1024


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        before = os.fstat(f.fileno())
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
        after = os.fstat(f.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("attachment changed during hashing")
    return h.hexdigest()


def prepare(conversation_id, base, chat, media_dir):
    cid = str(UUID(conversation_id))
    chat = Path(chat)
    if chat.stat().st_size > MAX_BODY:
        raise ValueError("source exceeds bounded prototype limit")
    raw = chat.read_bytes()
    if len(raw) > MAX_BODY:
        raise ValueError("source exceeds bounded prototype limit")
    # Strict decoding avoids silently replacing undecodable source evidence.
    text = raw.decode("utf-8-sig")
    parsed = parse_observations(text)
    hashes = {}
    if media_dir is not None:
        root = Path(media_dir).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("media root must be a directory")
        for row in parsed:
            name = row.attachment_filename
            if not name:
                continue
            if name in (".", "..") or Path(name).name != name or "/" in name or "\\" in name or ":" in name:
                raise ValueError("unsafe attachment basename")
            path = root / name
            if path.is_symlink():
                raise ValueError("attachment symlink not accepted")
            if path.is_file():
                if path.resolve().parent != root:
                    raise ValueError("attachment outside media root")
                hashes[row.ordinal] = sha256_file(path)
    rows = [asdict(row) for row in parse_observations(text, hashes)]
    body = {"source_sha256": hashlib.sha256(raw).hexdigest(),
            "projection": PARSER_PROJECTION, "observations": rows}
    op = normalized_operation({"kind": "import", "base": base, "request_key": digest(body), **body})
    op.pop("kind")
    return {"conversation_id": cid, "operation": op}


def write_once(path, text):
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
    def __init__(self, endpoint, token):
        url = urlsplit(endpoint)
        if (url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))) or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("HTTPS required except explicit loopback test endpoint")
        if not token or "\n" in token or "\r" in token:
            raise ValueError("missing or invalid token")
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.opener = build_opener(NoRedirect())

    def request(self, cid, suffix, payload=None):
        cid = str(UUID(cid))
        url = self.endpoint + "/v1/conversations/" + cid + "/" + suffix
        body = None if payload is None else canonical(payload).encode("utf-8")
        if body is not None and len(body) > MAX_BODY:
            raise ValueError("request exceeds bound")
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            with self.opener.open(Request(url, data=body, headers=headers), timeout=60) as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise ValueError("unexpected evidence response")
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE:
                    raise ValueError("response exceeds bound")
                return json.loads(data)
        except HTTPError as exc:
            # Never log remote bodies, token, or evidence. Keep pending files.
            raise RuntimeError(f"evidence request rejected (HTTP {exc.code})") from None

    def head(self, cid):
        cid = str(UUID(cid))
        value = self.request(cid, "head")
        if value.get("conversation_id") != cid or type(value.get("revision")) is not int or value["revision"] < 0:
            raise ValueError("invalid head receipt")
        return value["revision"]

    def submit(self, pending):
        if type(pending) is not dict or set(pending) != {"conversation_id", "operation"}:
            raise ValueError("invalid pending proposal")
        cid = str(UUID(pending["conversation_id"]))
        op = pending["operation"]
        if "kind" in op:
            raise ValueError("unexpected operation kind")
        normalized_operation({"kind": "import", **op})
        expected = digest({"conversation_id": cid, "projection": op["projection"],
                           "observations": op["observations"]})
        result = self.request(cid, "operations/import", op).get("result")
        if (type(result) is not dict or set(result) != {"import_id", "base", "target", "new_ids", "matches", "conflict_ids"}
                or result["import_id"] != expected or type(result["base"]) is not int
                or type(result["target"]) is not int or not 0 <= result["base"] < result["target"]
                or any(type(result[k]) is not list for k in ("new_ids", "matches", "conflict_ids"))
                or sum(len(result[k]) for k in ("new_ids", "matches", "conflict_ids")) != len(op["observations"])):
            raise ValueError("commit receipt not verified")
        return result

    def delta(self, cid, base, target=None):
        args = {"base": base}
        if target is not None:
            args["target"] = target
        result = self.request(cid, "delta?" + urlencode(args))
        validate_delta(result, cid, base, target)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--chat", type=Path, required=True)
    p.add_argument("--media-dir", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("submit")
    p.add_argument("--pending", type=Path, required=True)
    p.add_argument("--receipt", type=Path, required=True)
    p = sub.add_parser("head")
    p.add_argument("--conversation", required=True)
    p = sub.add_parser("fetch")
    p.add_argument("--conversation", required=True)
    p.add_argument("--base", type=int, required=True)
    p.add_argument("--target", type=int)
    p.add_argument("--json-out", type=Path, required=True)
    p.add_argument("--markdown-out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            pending = prepare(args.conversation, args.base, args.chat, args.media_dir)
            write_once(args.out, canonical(pending))
            print("Prepared text-only proposal; not committed.")
            return
        client = Client(os.environ["WAT_EVIDENCE_URL"], os.environ["WAT_EVIDENCE_TOKEN"])
        if args.command == "submit":
            if args.pending.stat().st_size > MAX_BODY:
                raise ValueError("pending proposal exceeds bound")
            result = client.submit(json.loads(args.pending.read_text(encoding="utf-8")))
            write_once(args.receipt, canonical(result))
            print("Commit receipt verified; pending proposal retained.")
        elif args.command == "head":
            print(client.head(args.conversation))
        else:
            result = client.delta(args.conversation, args.base, args.target)
            write_once(args.json_out, canonical(result))
            write_once(args.markdown_out, render_markdown(result))
            print("Delta verified and rendered; no consumer acknowledgment sent.")
    except Exception as exc:
        # CLI must not print raw request or credential values.
        parser.exit(1, f"Evidence client failed: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
