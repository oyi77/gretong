"""Regression tests for the farmer stack: egress, mailbox, browser, probe."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer

from gretong import browser as br
from gretong import farmer as fm
from gretong.egress import (
    BurnStore,
    Egress,
    Route,
    _script_argv,
    normalize_proxy_url,
    parse_proxy,
)
from gretong.mailbox import (
    Inbox,
    MailboxRefused,
    MailRouter,
    MailStore,
    Provider,
    extract_verification,
)
from gretong.catalog import Catalog
from gretong.upstream import Upstream, probe_account
from gretong.vault import Account


class HomeMixin:
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="grt-farm-"))
        self._env = dict(os.environ)
        os.environ["GRETONG_HOME"] = str(self.home)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.home, ignore_errors=True)


class BaseCase(HomeMixin, unittest.TestCase):
    pass


class EgressFixTests(BaseCase):
    def test_normalize_and_parse_socks_variants(self) -> None:
        self.assertEqual(normalize_proxy_url("socks5h://127.0.0.1:1080"), "socks5://127.0.0.1:1080")
        self.assertEqual(normalize_proxy_url("socks://127.0.0.1:1080"), "socks5://127.0.0.1:1080")
        self.assertEqual(normalize_proxy_url("socks4a://127.0.0.1:1080"), "socks4://127.0.0.1:1080")
        self.assertEqual(normalize_proxy_url("user:pw@127.0.0.1:8080"), "http://user:pw@127.0.0.1:8080")
        route = parse_proxy("socks5h://127.0.0.1:1080")
        self.assertEqual(route.kind, "socks5")
        self.assertEqual(route.endpoint, ("socks5", "127.0.0.1", 1080))
        self.assertEqual(route.port, 1080)
        self.assertEqual(route.browser_proxy, "socks5://127.0.0.1:1080")
        self.assertIsNone(Route().browser_proxy)

    def test_duplicate_endpoints_are_collapsed(self) -> None:
        (self.home / "proxies.txt").write_text(
            "socks5://127.0.0.1:1080\nsocks5h://127.0.0.1:1080\nhttp://127.0.0.1:8080\n",
            encoding="utf-8",
        )
        routes = Egress().load_routes()
        urls = [r.url for r in routes if not r.is_direct]
        self.assertEqual(urls, ["socks5://127.0.0.1:1080", "http://127.0.0.1:8080"])
        self.assertTrue(routes[-1].is_direct)

    def test_legacy_burned_json_is_normalized(self) -> None:
        store_dir = self.home / "store"
        store_dir.mkdir(parents=True, exist_ok=True)
        future = time.time() + 3600
        (store_dir / "burned.json").write_text(
            json.dumps(
                {
                    "version": 3,
                    "routes": {},
                    "networks": {"203.0.113.5": future},
                    "observed": {"0": "203.0.113.5"},
                }
            ),
            encoding="utf-8",
        )
        burn = BurnStore()
        data = burn.load()
        self.assertEqual(data["networks"]["203.0.113.5"]["until"], future)
        self.assertEqual(data["observed"]["0"], {"ip": "203.0.113.5", "at": 0.0})
        self.assertTrue(burn.network_burned("203.0.113.5"))
        route = Route(url="socks5://127.0.0.1:1080", kind="socks5", label="socks5://127.0.0.1:1080", ip="203.0.113.5")
        self.assertTrue(burn.route_burned(route))

    def test_park_only_parks_route_and_ignores_direct(self) -> None:
        burn = BurnStore()
        route = parse_proxy("http://127.0.0.1:9")
        burn.park_route(route, "probe failed")
        self.assertTrue(burn.route_burned(route))
        self.assertEqual(burn.load()["networks"], {})
        burn.park_route(Route(), "probe failed")
        self.assertEqual(burn.load()["routes"].keys(), {route.label})

    def test_script_argv_passes_port_and_burned_ip(self) -> None:
        target = Route(url="socks5://127.0.0.5:57476", kind="socks5", label="socks5://127.0.0.5:57476", ip="104.28.1.2")
        ps1 = _script_argv(Path("rotate.ps1"), target)
        self.assertEqual(ps1[-4:], ["-PortArg", "57476", "-BurnedArg", "104.28.1.2"])
        py = _script_argv(Path("rotate.py"), target)
        self.assertEqual(py[0], sys.executable)
        self.assertEqual(py[-1], "57476")

    def test_load_routes_merges_live_supervisor_exits(self) -> None:
        egress_dir = self.home / "egress"
        egress_dir.mkdir(parents=True, exist_ok=True)
        (egress_dir / "state.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "urls": [
                        "socks5h://127.0.0.1:9150",
                        "http://127.0.0.1:41000",
                        "http://127.0.0.1:41000",
                        "",
                    ],
                }
            ),
            encoding="utf-8",
        )
        routes = Egress().load_routes()
        urls = [r.url for r in routes if not r.is_direct]
        self.assertIn("socks5://127.0.0.1:9150", urls)
        self.assertIn("http://127.0.0.1:41000", urls)
        self.assertEqual(urls.count("http://127.0.0.1:41000"), 1)
        # Direct stays ahead of supervisor exits so the proven direct path is
        # used while available; the managed exits are only fallbacks.
        direct_index = next(i for i, r in enumerate(routes) if r.is_direct)
        for url in ("socks5://127.0.0.1:9150", "http://127.0.0.1:41000"):
            self.assertGreater(next(i for i, r in enumerate(routes) if r.url == url), direct_index)

    def test_direct_signup_cooling_is_capped_by_retry_wait(self) -> None:
        egress = Egress()
        before = time.time()
        fm.Farmer._burn_signup_route(SimpleNamespace(egress=egress), Route(), "429 code 1111 refused")
        data = egress.burn_store.load()
        entry = data["routes"]["direct"]
        self.assertGreater(entry["until"], before)
        self.assertLessEqual(entry["until"] - before, min(fm.ROUTE_COOLDOWN_S, fm.LIMIT_WAIT_S) + 1.0)
        self.assertEqual(data["networks"], {})
        proxied = parse_proxy("http://127.0.0.1:9")
        proxied.ip = "203.0.113.9"
        fm.Farmer._burn_signup_route(SimpleNamespace(egress=egress), proxied, "429 code 1111 refused")
        data = egress.burn_store.load()
        self.assertIn(proxied.label, data["routes"])
        self.assertIn(proxied.ip, data["networks"])


class EgressAsyncTests(HomeMixin, unittest.IsolatedAsyncioTestCase):
    async def test_probe_falls_back_across_urls(self) -> None:
        calls: list[str] = []

        async def bad(_request: web.Request) -> web.Response:
            calls.append("bad")
            return web.Response(status=503, text="down")

        async def good(_request: web.Request) -> web.Response:
            calls.append("good")
            return web.Response(text="203.0.113.7\n")

        app = web.Application()
        app.router.add_get("/bad", bad)
        app.router.add_get("/good", good)
        server = TestServer(app)
        await server.start_server()
        try:
            base = str(server.make_url("")).rstrip("/")
            os.environ["GRETONG_PROBE_URLS"] = f"{base}/bad,{base}/good"
            egress = Egress()
            ok, ip = await egress.probe(Route())
            self.assertTrue(ok)
            self.assertEqual(ip, "203.0.113.7")
            self.assertEqual(calls, ["bad", "good"])
            self.assertEqual(egress.burn_store.load()["routes"], {})
        finally:
            await server.close()

    async def test_probe_failure_parks_proxy_not_direct(self) -> None:
        async def down(_request: web.Request) -> web.Response:
            return web.Response(status=503, text="down")

        app = web.Application()
        app.router.add_get("/down", down)
        server = TestServer(app)
        await server.start_server()
        try:
            base = str(server.make_url("")).rstrip("/")
            os.environ["GRETONG_PROBE_URLS"] = f"{base}/bad,{base}/down"
            egress = Egress()
            ok, _ = await egress.probe(Route())
            self.assertFalse(ok)
            self.assertEqual(egress.burn_store.load()["routes"], {})

            proxy_route = parse_proxy("http://127.0.0.1:9")
            ok, _ = await egress.probe(proxy_route)
            self.assertFalse(ok)
            data = egress.burn_store.load()
            self.assertIn(proxy_route.label, data["routes"])
            self.assertEqual(data["networks"], {})
        finally:
            await server.close()

    async def test_rotate_clears_parked_route(self) -> None:
        script = self.home / "rotate.py"
        script.write_text("import sys\nraise SystemExit(0)\n", encoding="utf-8")
        os.environ["GRETONG_ROTATE_SCRIPT"] = str(script)
        burn = BurnStore()
        target = parse_proxy("http://127.0.0.1:9")
        burn.park_route(target, "probe failed")
        self.assertTrue(burn.route_burned(target))
        egress = Egress(burn)
        self.assertTrue(await egress.rotate(target))
        self.assertFalse(burn.route_burned(target))


class MailFixTests(BaseCase):
    def test_extract_long_link_token_and_noise(self) -> None:
        token = "A" * 256
        link = f"https://dash.cloudflare.com/email-verification?token={token}"
        body = (
            f"<p>Please confirm your email: <a href=\"{link}\">Verify</a></p>"
            "<p><a href=\"https://example.com/privacy?token=x\">Privacy</a></p>"
        )
        code, found = extract_verification(body)
        self.assertEqual(code, "")
        self.assertEqual(found, link)

    def test_extract_ignores_zero_code_and_unescapes(self) -> None:
        code, link = extract_verification("Security code 000000, real code 482913")
        self.assertEqual(code, "482913")
        self.assertEqual(link, "")
        code, link = extract_verification(
            "https://dash.cloudflare.com/sign-up?token=abc123&amp;x=1"
        )
        self.assertEqual(link, "https://dash.cloudflare.com/sign-up?token=abc123&x=1")
        self.assertEqual(code, "abc123")

    def test_router_skips_cooled_provider(self) -> None:
        class FakeProvider(Provider):
            def __init__(self, name: str) -> None:
                self.name = name
                self.created = 0

            async def domains(self, session):  # type: ignore[override]
                return []

            async def create(self, session, domain=None):  # type: ignore[override]
                self.created += 1
                return Inbox(address=f"x@{self.name}.test", provider=self, domain=f"{self.name}.test")

            async def messages(self, session, inbox):  # type: ignore[override]
                return []

        first = FakeProvider("first")
        second = FakeProvider("second")
        store = MailStore(0)
        store.cool("first")
        router = MailRouter(store, providers=[first, second])
        inbox = self._run(router.open())
        self.assertEqual(inbox.provider.name, "second")
        self.assertEqual(first.created, 0)

    def _run(self, coro):
        import asyncio

        return asyncio.run(coro)


class UpstreamProbeTests(HomeMixin, unittest.IsolatedAsyncioTestCase):
    async def test_probe_account_retries_401_then_succeeds(self) -> None:
        calls = {"n": 0}

        async def chat(request: web.Request) -> web.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return web.json_response({"errors": [{"message": "invalid token"}]}, status=401)
            return web.json_response(
                {
                    "id": "chatcmpl-1",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                }
            )

        app = web.Application()
        app.router.add_post("/accounts/{account_id}/ai/v1/chat/completions", chat)
        server = TestServer(app)
        await server.start_server()
        try:
            os.environ["GRETONG_PROBE_DELAY"] = "0"
            os.environ["GRETONG_PROBE_ATTEMPTS"] = "2"
            account = Account(email="a@drumika.com", api_token="cfut_x", account_id="acct-1")
            ok, detail = await probe_account(
                account,
                base_url=str(server.make_url("")).rstrip("/"),
                models=["@grt/qwen3.8-27b"],
                attempts=2,
            )
            self.assertTrue(ok, detail)
            self.assertEqual(calls["n"], 2)
        finally:
            await server.close()


class UpstreamStreamTests(HomeMixin, unittest.IsolatedAsyncioTestCase):
    async def test_stream_chunks_survive_session_close(self) -> None:
        async def chat(request: web.Request) -> web.StreamResponse:
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp

        app = web.Application()
        app.router.add_post("/accounts/{account_id}/ai/v1/chat/completions", chat)
        server = TestServer(app)
        await server.start_server()

        class _Pool:
            def __init__(self, account: Account) -> None:
                self.account = account
                self.success: list[str] = []

            def accounts(self) -> list[Account]:
                return [self.account]

            def mark_success(self, account_id: str) -> None:
                self.success.append(account_id)

            def burn(self, *_args) -> None:
                pass

            def park(self, *_args) -> None:
                pass

        try:
            catalog = Catalog()
            catalog.seed()
            account = Account(email="a@drumika.com", api_token="cfut_x", account_id="acct-1")
            pool = _Pool(account)
            upstream = Upstream(pool, catalog, base_url=str(server.make_url("")).rstrip("/"))
            completion = await upstream.complete(
                {"messages": [{"role": "user", "content": "hi"}]},
                ["@grt/qwen3.8-27b"],
                stream=True,
            )
            self.assertTrue(completion.stream)
            self.assertIsNotNone(completion.chunks)
            got = b""
            async for piece in completion.chunks:  # type: ignore[union-attr]
                got += piece
            self.assertIn(b'"content":"hi"', got)
            self.assertIn(b"[DONE]", got)
            self.assertEqual(pool.success, [account.id])
        finally:
            await server.close()


class BrowserFixTests(BaseCase):
    def test_headless_default_opt_out_and_proxy_normalization(self) -> None:
        exe = self.home / "chrome.exe"
        exe.write_bytes(b"")
        saved = {k: os.environ.get(k) for k in ("GRETONG_BROWSER_HEADLESS", "GRETONG_BROWSER_HEADFUL")}
        try:
            os.environ.pop("GRETONG_BROWSER_HEADLESS", None)
            os.environ.pop("GRETONG_BROWSER_HEADFUL", None)
            browser = br.Browser(self.home / "profile", proxy="socks5h://127.0.0.1:57476", executable=exe)
            cmd = browser._build_command()
            self.assertIn("--proxy-server=socks5://127.0.0.1:57476", cmd)
            self.assertIn("--headless=new", cmd)
            ua = [arg for arg in cmd if arg.startswith("--user-agent=")]
            self.assertEqual(len(ua), 1)
            self.assertNotIn("HeadlessChrome", ua[0])
            self.assertTrue(ua[0].startswith("--user-agent=Mozilla/5.0"))
            self.assertTrue(br._headless_enabled())
            # Explicit headless values stay headless.
            os.environ["GRETONG_BROWSER_HEADLESS"] = "1"
            self.assertIn("--headless=new", br.Browser(self.home / "p2", executable=exe)._build_command())
            # Opt out for a visible debugging session.
            os.environ["GRETONG_BROWSER_HEADLESS"] = "0"
            cmd = br.Browser(self.home / "p3", executable=exe)._build_command()
            self.assertNotIn("--headless=new", cmd)
            self.assertFalse(br._headless_enabled())
            os.environ.pop("GRETONG_BROWSER_HEADLESS", None)
            os.environ["GRETONG_BROWSER_HEADFUL"] = "1"
            self.assertNotIn("--headless=new", br.Browser(self.home / "p4", executable=exe)._build_command())
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_page_helpers_use_data_testid_selectors(self) -> None:
        source = Path(br.__file__).read_text(encoding="utf-8")
        self.assertIn("data-testid=signup-input-email", source)
        self.assertIn("data-testid=challenge-widget-container", source)
        self.assertIn("data-testid=login-input-email", source)
        self.assertIn("Input.insertText", source)


class _FakePage:
    def __init__(self, responses=None, href: str = "https://dash.cloudflare.com/sign-up") -> None:
        self.responses = responses or []
        self.href = href

    async def evaluate(self, expression: str, **_kwargs):
        if expression == "location.href":
            return self.href
        if "one-time-code" in expression:
            return False
        return False


class FarmerWaitTests(HomeMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._orig_hooks = fm.br.read_hook_responses

        async def _no_hooks(page, needle=""):
            return []

        fm.br.read_hook_responses = _no_hooks  # type: ignore[assignment]
        self.farmer = fm.Farmer()

    async def asyncTearDown(self) -> None:
        fm.br.read_hook_responses = self._orig_hooks  # type: ignore[assignment]

    async def test_only_user_create_200_means_created(self) -> None:
        now = time.time()
        page = _FakePage([SimpleNamespace(url="https://dash.cloudflare.com/api/v4/user", status=403, body="{}", at=now)])
        self.assertTrue(await self.farmer._wait_signup(page, now - 0.01, timeout=0.4) is None)
        page = _FakePage([SimpleNamespace(url="https://dash.cloudflare.com/api/v4/user/create", status=200, body="{}", at=now)])
        self.assertTrue(await self.farmer._wait_signup(page, now - 0.01, timeout=0.4))

    async def test_user_create_429_is_refused(self) -> None:
        now = time.time()
        page = _FakePage(
            [SimpleNamespace(url="https://dash.cloudflare.com/api/v4/user/create", status=429, body="{}", at=now)]
        )
        self.assertIs(await self.farmer._wait_signup(page, now - 0.01, timeout=0.4), False)

    async def test_dashboard_redirect_means_created(self) -> None:
        page = _FakePage([], href="https://dash.cloudflare.com/abc123/home")
        self.assertTrue(await self.farmer._wait_signup(page, time.time(), timeout=0.4))

    def test_token_from_link(self) -> None:
        self.assertEqual(
            fm.Farmer._token_from_link("https://dash.cloudflare.com/email-verification?token=abc_123"),
            "abc_123",
        )
        self.assertEqual(fm.Farmer._token_from_link("https://dash.cloudflare.com/none"), "")


if __name__ == "__main__":
    unittest.main()
