"""Cloudflare Access transport contract; no live credentials or network."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"src"))
from local_sync import Client, NoRedirect

CID="12345678-1234-5678-1234-567812345678"

class AccessClientTests(unittest.TestCase):
    def test_dual_headers_and_environment(self):
        with patch.dict(os.environ,{"WAT_EVIDENCE_URL":"https://wat.example.invalid",
            "WAT_EVIDENCE_TOKEN":"app-fixture","WAT_CF_ACCESS_CLIENT_ID":"id-fixture",
            "WAT_CF_ACCESS_CLIENT_SECRET":"secret-fixture"},clear=True):
            client=Client.from_env()
        with patch.object(client.opener,"open",side_effect=HTTPError("https://wat.example.invalid",403,"denied",{},None)) as call:
            with self.assertRaisesRegex(RuntimeError,"HTTP 403") as err:
                client.head(CID)
            req=call.call_args.args[0]
            headers={k.lower():v for k,v in req.header_items()}
            self.assertEqual(headers["authorization"],"Bearer app-fixture")
            self.assertEqual(headers["cf-access-client-id"],"id-fixture")
            self.assertEqual(headers["cf-access-client-secret"],"secret-fixture")
            self.assertNotIn("secret-fixture",str(err.exception))
            self.assertEqual(req.type,"https")

    def test_invalid_pairs_and_whitespace(self):
        for a,b in [("id",None),(None,"secret"),("","secret"),("id",""),("id ","secret"),("id","a\r\nb"),("id","a\tb"),("id","é")]:
            with self.subTest(a=a,b=b):
                with self.assertRaises(ValueError):
                    Client("https://wat.example.invalid","app",access_client_id=a,access_client_secret=b)

    def test_access_never_over_http(self):
        with self.assertRaises(ValueError):
            Client("http://127.0.0.1:8080","app",access_client_id="id",access_client_secret="secret")

    def test_bearer_only_unchanged(self):
        with patch.dict(os.environ,{"WAT_EVIDENCE_URL":"http://127.0.0.1:8080","WAT_EVIDENCE_TOKEN":"app"},clear=True):
            c=Client.from_env()
        with patch.object(c.opener,"open",side_effect=HTTPError("http://127.0.0.1:8080",401,"denied",{},None)) as call:
            with self.assertRaisesRegex(RuntimeError,"HTTP 401"):
                c.head(CID)
            h={k.lower():v for k,v in call.call_args.args[0].header_items()}
            self.assertEqual(h["authorization"],"Bearer app")
            self.assertNotIn("cf-access-client-id",h)
            self.assertNotIn("cf-access-client-secret",h)

    def test_redirect_denied(self):
        from urllib.request import Request
        handler=NoRedirect()
        req=Request("https://wat.example.invalid",headers={"CF-Access-Client-Secret":"fixture"})
        self.assertIsNone(handler.redirect_request(req,None,302,"redirect",{},"https://other.example.invalid"))
        c=Client("https://wat.example.invalid","app",access_client_id="id",access_client_secret="secret")
        with patch.object(c.opener,"open",side_effect=HTTPError(req.full_url,302,"redirect",{},None)) as call:
            with self.assertRaisesRegex(RuntimeError,"HTTP 302"):
                c.head(CID)
            self.assertEqual(call.call_count,1)
