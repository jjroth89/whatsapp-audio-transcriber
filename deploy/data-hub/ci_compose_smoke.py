"""Run inside the disposable CI API container, never against a real deployment."""
import json
import os
import sys
from dataclasses import asdict
from hashlib import sha256
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
from whatsapp_transcriber.data_hub.delta_artifact import validate_delta
from whatsapp_transcriber.data_hub.postgres_journal import canonical
from whatsapp_transcriber.data_hub.windowed_reconciliation import (
    PARSER_PROJECTION,
    parse_observations,
)

CID = "12345678-1234-5678-1234-567812345678"
URL = "http://127.0.0.1:8080/v1/conversations/" + CID


def get(suffix, token="fixture-api", payload=None):
    body = None if payload is None else canonical(payload).encode()
    req = Request(
        URL + "/" + suffix,
        data=body,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    with urlopen(req, timeout=10) as r:
        assert r.status == 200
        return json.loads(r.read())


assert os.geteuid() == 10001
assert not os.path.exists("/var/run/docker.sock")
assert json.loads(urlopen("http://127.0.0.1:8080/ready", timeout=10).read()) == {
    "status": "ready"
}
if len(sys.argv) == 3 and sys.argv[1] == "--restore":
    restored = get("delta?base=0&target=1")
    assert restored["sha256"] == sys.argv[2]
    data = validate_delta(restored, CID, 0, 1)
    mid = data["events"][0]["payload"]["message_id"]
    assert get("head")["revision"] == 1
    assert get("messages/" + mid)["body"]["message_id"] == mid
    with psycopg.connect(os.environ["MAS_DATA_HUB_DATABASE_DSN"]) as conn:
        conn.execute("SET LOCAL search_path TO conversation_sync, pg_catalog")
        assert conn.execute("SELECT count(*) FROM conversation_message_version").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM conversation_command").fetchone()[0] == 1
    print(
        "PASS: restored database ready, exact delta SHA-256 and materialized history verified without writes"
    )
    sys.exit(0)

text = "01/01/2026, 10:00 - Ana: Proponho R$ 100,00"
payload = {
    "base": 0,
    "request_key": "fixture-1",
    "source_sha256": sha256(text.encode()).hexdigest(),
    "projection": PARSER_PROJECTION,
    "observations": [asdict(o) for o in parse_observations(text)],
}
receipt = get("operations/import", payload=payload)["result"]
assert receipt["target"] == 1
assert get("operations/import", payload=payload)["result"] == receipt
delta = get("delta?base=0")
data = validate_delta(delta, CID, 0, 1)
assert data["events"][0]["payload"]["observation"]["content"] == "Proponho R$ 100,00"
mid = receipt["new_ids"][0]
assert get("messages/" + mid)["body"]["message_id"] == mid
try:
    get("operations/import", token="fixture-reader", payload=payload)
    raise AssertionError("read-only token could mutate")
except HTTPError as exc:
    assert exc.code == 403

# The API role can append but cannot alter/delete immutable audit records or create tables.
for statement in (
    "DELETE FROM conversation_command WHERE false",
    "UPDATE conversation_event SET revision=revision WHERE false",
    "UPDATE conversation_message_version SET version=version WHERE false",
    "UPDATE conversation_conflict SET record=record WHERE false",
    "DELETE FROM conversation_ack WHERE false",
    "DELETE FROM conversation_principal WHERE false",
    "UPDATE conversation_principal SET role='admin' WHERE false",
    "DELETE FROM conversation_metadata WHERE false",
    "CREATE TABLE forbidden(id int)",
):
    try:
        with psycopg.connect(os.environ["MAS_DATA_HUB_DATABASE_DSN"]) as conn:
            conn.execute("SET LOCAL search_path TO conversation_sync, pg_catalog")
            conn.execute(statement)
        raise AssertionError("restricted role allowed forbidden operation")
    except psycopg.errors.InsufficientPrivilege:
        pass

print(
    "PASS: non-root image, real readiness, scoped HTTP import/replay/delta/history, immutable-table and DDL denial"
)
print("DELTA_SHA256=" + delta["sha256"])
