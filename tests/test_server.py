import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from curl_cffi.requests import Cookies
from fastapi import HTTPException
from fastapi.middleware.cors import CORSMiddleware

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from gemini_webapi.exceptions import APIError  # noqa: E402
import server  # noqa: E402


class _FakeCookie:
    def __init__(self, name: str, value: str):
        self.name = name
        self.value = value


class _FakeCookieJar:
    def __init__(self, items: dict[str, str]):
        self.jar = [_FakeCookie(k, v) for k, v in items.items()]


class TestServer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig_cookies_file = server.COOKIES_FILE
        self._orig_client = server.state.client
        self._orig_cookies = dict(server.state.original_cookies)
        self._orig_updated_at = server.state.cookies_updated_at
        server.state.client = None
        server.state.original_cookies = {}
        server.state.cookies_updated_at = None

    def tearDown(self):
        server.COOKIES_FILE = self._orig_cookies_file
        server.state.client = self._orig_client
        server.state.original_cookies = self._orig_cookies
        server.state.cookies_updated_at = self._orig_updated_at

    async def test_only_essential_auth_cookies_are_loaded_on_startup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_path = Path(tmpdir) / "cookies.json"
            cookie_path.write_text(
                json.dumps(
                    {
                        "updated_at": "2026-06-13T00:00:00Z",
                        "cookies": {
                            "__Secure-1PSID": "psid-val",
                            "__Secure-1PSIDTS": "psidts-val",
                            "__Secure-OSID": "osid-val",
                            "NID": "stale-nid-val",
                            "__Secure-1PSIDCC": "stale-cc-val",
                        },
                    }
                ),
                encoding="utf-8",
            )
            server.COOKIES_FILE = cookie_path

            with (
                patch.object(server.GeminiClient, "init", new_callable=AsyncMock),
                patch.object(server.GeminiClient, "close", new_callable=AsyncMock),
            ):
                async with server.lifespan(server.app):
                    self.assertIsNotNone(server.state.client)
                    jar_map = {
                        c.name: (c.value, c.domain) for c in server.state.client.cookies.jar
                    }
                    self.assertEqual(jar_map.get("__Secure-1PSID"), ("psid-val", ".google.com"))
                    self.assertEqual(jar_map.get("__Secure-1PSIDTS"), ("psidts-val", ".google.com"))
                    self.assertEqual(jar_map.get("__Secure-OSID"), ("osid-val", "gemini.google.com"))
                    self.assertNotIn("NID", jar_map)
                    self.assertNotIn("__Secure-1PSIDCC", jar_map)
                    self.assertNotIn("cookies", server.state.client.kwargs)

                    status_resp = await server.get_status()
                    self.assertEqual(status_resp["status"], "healthy")
                    self.assertEqual(
                        status_resp["cookies_updated_at"], "2026-06-13T00:00:00Z"
                    )

    async def test_failed_init_leaves_client_none_and_reports_degraded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_path = Path(tmpdir) / "cookies.json"
            cookie_path.write_text(
                json.dumps({"cookies": {"__Secure-1PSID": "psid-val"}}),
                encoding="utf-8",
            )
            server.COOKIES_FILE = cookie_path

            with patch.object(
                server.GeminiClient,
                "init",
                new_callable=AsyncMock,
                side_effect=RuntimeError("connection timed out"),
            ):
                async with server.lifespan(server.app):
                    self.assertIsNone(server.state.client)
                    status_resp = await server.get_status()
                    self.assertEqual(status_resp["status"], "degraded")

    def test_save_cookies_state_writes_atomically_and_updates_timestamp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_path = Path(tmpdir) / "cookies.json"
            server.COOKIES_FILE = cookie_path
            server.state.original_cookies = {"__Secure-1PSID": "psid-val"}
            server.state.client = SimpleNamespace(
                cookies=_FakeCookieJar(
                    {
                        "__Secure-1PSID": "psid-val",
                        "__Secure-1PSIDTS": "rotated-token",
                    }
                )
            )

            server.save_cookies_state()

            saved = json.loads(cookie_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["cookies"]["__Secure-1PSIDTS"], "rotated-token")
            self.assertEqual(saved["updated_at"], server.state.cookies_updated_at)
            # Ensure atomic replace left no temporary files behind
            leftover = [p.name for p in Path(tmpdir).iterdir() if p.suffix == ".tmp"]
            self.assertEqual(leftover, [])

    async def test_generate_sanitizes_internal_errors(self):
        fake_client = SimpleNamespace(
            cookies=_FakeCookieJar({}),
            generate_content=AsyncMock(
                side_effect=RuntimeError("secret proxy http://user:pass@10.0.0.1:3128")
            ),
        )
        server.state.client = fake_client

        with self.assertRaises(HTTPException) as ctx:
            await server.api_generate_image(
                server.GenerateRequest(prompt="a cute dragon", no_hd=True)
            )

        self.assertEqual(ctx.exception.status_code, 500)
        self.assertNotIn("10.0.0.1", ctx.exception.detail)
        self.assertNotIn("secret proxy", ctx.exception.detail)

    async def test_generate_prepends_image_generation_prefix(self):
        fake_response = SimpleNamespace(text="Done.", images=[])
        generate_mock = AsyncMock(return_value=fake_response)
        server.state.client = SimpleNamespace(
            cookies=_FakeCookieJar({}),
            generate_content=generate_mock,
        )

        await server.api_generate_image(
            server.GenerateRequest(prompt="a cute dragon", no_hd=True)
        )
        sent_prompt = generate_mock.call_args.args[0]
        self.assertTrue(sent_prompt.startswith("Generate an image of a cute dragon"))

        generate_mock.reset_mock()
        await server.api_generate_image(
            server.GenerateRequest(prompt="Generate an image of a cat", no_hd=True)
        )
        sent_prompt_2 = generate_mock.call_args.args[0]
        self.assertTrue(sent_prompt_2.startswith("Generate an image of a cat\n"))

    def test_cors_does_not_enable_credentials_with_wildcard_origin(self):
        cors_mw = [
            m for m in server.app.user_middleware if m.cls is CORSMiddleware
        ]
        self.assertEqual(len(cors_mw), 1)
        kwargs = cors_mw[0].kwargs
        if "*" in kwargs.get("allow_origins", []):
            self.assertFalse(kwargs.get("allow_credentials", False))

    async def test_client_init_does_not_deadlock_when_init_rpc_returns_non_200(self):
        """Regression test: _init_rpc failing with non-200 used to call close() and
        trigger @running retry -> re-entrant init() -> permanent self-deadlock on _lock."""
        fake_session = SimpleNamespace(
            cookies=Cookies(),
            timeout=30,
            post=AsyncMock(return_value=SimpleNamespace(status_code=403, text="Forbidden")),
            close=AsyncMock(),
        )
        client = server.GeminiClient(secure_1psid="psid-val", secure_1psidts="psidts-val")

        with (
            patch(
                "gemini_webapi.client.get_access_token",
                new_callable=AsyncMock,
                return_value=("tok", "bl", "sid", "en", "pid", fake_session),
            ),
            patch("gemini_webapi.client.save_cookies"),
        ):
            with self.assertRaises(APIError):
                await asyncio.wait_for(
                    client.init(timeout=5, auto_close=False, auto_refresh=False),
                    timeout=3,
                )
            self.assertFalse(client._running)
            self.assertFalse(client._initializing)
            self.assertFalse(client._lock.locked())


if __name__ == "__main__":
    unittest.main()
