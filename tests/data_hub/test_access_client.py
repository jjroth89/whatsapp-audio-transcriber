"""Cloudflare Access transport contract; no live credentials or network."""
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from urllib.error import HTTPError

from whatsapp_transcriber.data_hub.client import Client, NoRedirect

CID = "12345678-1234-5678-1234-567812345678"


@contextmanager
def _isolated_data_hub_env(**values):
    cleaned = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MAS_DATA_HUB_", "WAT_"))
    }
    cleaned.update(values)
    with patch.dict(os.environ, cleaned, clear=True):
        yield


class AccessClientTests(unittest.TestCase):
    def test_dual_headers_and_environment(self):
        with _isolated_data_hub_env(
            MAS_DATA_HUB_URL="https://data-hub.example.invalid",
            MAS_DATA_HUB_TOKEN="app-fixture",
            MAS_DATA_HUB_CF_ACCESS_CLIENT_ID="id-fixture",
            MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET="secret-fixture",
        ):
            client = Client.from_env()
        with patch.object(
            client.opener,
            "open",
            side_effect=HTTPError("https://data-hub.example.invalid", 403, "denied", {}, None),
        ) as call:
            with self.assertRaisesRegex(RuntimeError, "HTTP 403") as err:
                client.head(CID)
            req = call.call_args.args[0]
            headers = {k.lower(): v for k, v in req.header_items()}
            self.assertEqual(headers["authorization"], "Bearer app-fixture")
            self.assertEqual(headers["cf-access-client-id"], "id-fixture")
            self.assertEqual(headers["cf-access-client-secret"], "secret-fixture")
            self.assertNotIn("secret-fixture", str(err.exception))
            self.assertEqual(req.type, "https")

    def test_invalid_pairs_and_whitespace(self):
        for a, b in [
            ("id", None),
            (None, "secret"),
            ("", "secret"),
            ("id", ""),
            ("id ", "secret"),
            ("id", "a\r\nb"),
            ("id", "a\tb"),
            ("id", "é"),
        ]:
            with self.subTest(a=a, b=b):
                with self.assertRaises(ValueError):
                    Client(
                        "https://data-hub.example.invalid",
                        "app",
                        access_client_id=a,
                        access_client_secret=b,
                    )

    def test_access_never_over_http(self):
        with self.assertRaises(ValueError):
            Client(
                "http://127.0.0.1:8080",
                "app",
                access_client_id="id",
                access_client_secret="secret",
            )

    def test_bearer_only_unchanged(self):
        with _isolated_data_hub_env(
            MAS_DATA_HUB_URL="http://127.0.0.1:8080",
            MAS_DATA_HUB_TOKEN="app",
        ):
            c = Client.from_env()
        with patch.object(
            c.opener,
            "open",
            side_effect=HTTPError("http://127.0.0.1:8080", 401, "denied", {}, None),
        ) as call:
            with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
                c.head(CID)
            h = {k.lower(): v for k, v in call.call_args.args[0].header_items()}
            self.assertEqual(h["authorization"], "Bearer app")
            self.assertNotIn("cf-access-client-id", h)
            self.assertNotIn("cf-access-client-secret", h)

    def test_redirect_denied(self):
        from urllib.request import Request

        handler = NoRedirect()
        req = Request(
            "https://data-hub.example.invalid",
            headers={"CF-Access-Client-Secret": "fixture"},
        )
        self.assertIsNone(
            handler.redirect_request(
                req, None, 302, "redirect", {}, "https://other.example.invalid"
            )
        )
        c = Client(
            "https://data-hub.example.invalid",
            "app",
            access_client_id="id",
            access_client_secret="secret",
        )
        with patch.object(
            c.opener,
            "open",
            side_effect=HTTPError(req.full_url, 302, "redirect", {}, None),
        ) as call:
            with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
                c.head(CID)
            self.assertEqual(call.call_count, 1)
