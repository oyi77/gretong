"""Hardening regressions: failure classification, store locking and stream cleanup."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("GRETONG_HOME", tempfile.mkdtemp(prefix="grt-hard-home-"))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402

from gretong import egress as egress_module  # noqa: E402
from gretong import iii as iii_module  # noqa: E402
from gretong import relay as relay_module  # noqa: E402
from gretong import server as server_module  # noqa: E402
from gretong.catalog import Catalog  # noqa: E402
from gretong.cli import cmd_pool  # noqa: E402
from gretong.config import Config  # noqa: E402
from gretong.egress import BurnStore, Egress, parse_proxy  # noqa: E402
from gretong.farmer import SlotStore  # noqa: E402
from gretong.iii import (  # noqa: E402
    _DIRECT_STREAM_QUEUE_MAX,
    IiiConfig,
    IiiEngine,
    _DirectStreamSession,
    _read_http_response_body,
    _route_key,
)
from gretong.mailbox import MailStore  # noqa: E402
from gretong.paths import ensure_home  # noqa: E402
from gretong.relay import RelayHandler  # noqa: E402
from gretong.server import Gateway  # noqa: E402
from gretong.upstream import (  # noqa: E402
    TRANSIENT_PARK_S,
    Completion,
    Upstream,
    UpstreamError,
    _retry_after,
    _seconds_until_utc_midnight,
)
from gretong.vault import Account, Pool  # noqa: E402

_ENV_KEYS = ("GRETONG_HOME", "III_DISABLED")


class HardeningBase:
    def setUp(self) -> None:
        self._saved = {key: os.environ.get(key) for key in _ENV_KEYS}
        self.home = Path(tempfile.mkdtemp(prefix="grt-hard-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        os.environ["III_DISABLED"] = "1"
        ensure_home()

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)


class RetryAfterHardeningTests(unittest.TestCase):
    @staticmethod
    def _resp(value: str | None) -> SimpleNamespace:
        headers = {} if value is None else {"Retry-After": value}
        return SimpleNamespace(headers=headers)

    def test_http_date_and_clamping(self) -> None:
        future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
        self.assertAlmostEqual(_retry_after(self._resp(future)), 120.0, delta=2.5)
        past = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=60), usegmt=True)
        self.assertEqual(_retry_after(self._resp(past)), 5.0)
        self.assertEqual(_retry_after(self._resp("999999999")), 7 * 86400.0)
        self.assertEqual(_retry_after(self._resp("-10")), 5.0)
        self.assertEqual(_retry_after(self._resp("not-a-date")), 60.0)
        self.assertEqual(_retry_after(self._resp("nan")), 60.0)
        self.assertEqual(_retry_after(self._resp(None)), 60.0)
        self.assertEqual(_retry_after(self._resp("0"), default=0.0, minimum=0.0), 0.0)

    def test_seconds_until_utc_midnight(self) -> None:
        midnight = 20000 * 86400.0
        self.assertAlmostEqual(_seconds_until_utc_midnight(midnight), 86400.0, places=3)
        self.assertAlmostEqual(_seconds_until_utc_midnight(midnight - 30.0), 35.0, places=3)
        self.assertAlmostEqual(_seconds_until_utc_midnight(midnight + 43200.0), 43205.0, places=3)


class UpstreamHardeningTests(HardeningBase, unittest.IsolatedAsyncioTestCase):
    def _server(self, handler) -> TestServer:  # noqa: ANN001
        app = web.Application()
        app.router.add_post("/accounts/{account_id}/ai/v1/chat/completions", handler)
        return TestServer(app)

    @staticmethod
    def _catalog() -> Catalog:
        catalog = Catalog()
        catalog.seed()
        return catalog

    @staticmethod
    def _pool(account: Account) -> Pool:
        pool = Pool()
        pool.ensure_file()
        pool.add(account)
        return pool

    @staticmethod
    def _account(account_id: str = "acc-1") -> Account:
        return Account(
            id=account_id, email="a@b.c", password="x",
            api_token="cfut_x", account_id="acct",
        )

    async def test_daily_quota_4006_parks_until_utc_midnight(self) -> None:
        calls = {"n": 0}

        async def chat(_request: web.Request) -> web.Response:
            calls["n"] += 1
            return web.json_response(
                {
                    "success": False,
                    "errors": [{
                        "code": 4006,
                        "message": (
                            "you have used up your daily free allocation of 10,000 neurons, "
                            "please upgrade to Cloudflare's Workers Paid plan if you would "
                            "like to continue usage."
                        ),
                    }],
                },
                status=400,
            )

        server = self._server(chat)
        await server.start_server()
        try:
            pool = self._pool(self._account())
            upstream = Upstream(pool, self._catalog(), base_url=str(server.make_url("")).rstrip("/"))
            with self.assertRaises(UpstreamError) as ctx:
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                )
            failure = ctx.exception.failure
            self.assertEqual(failure.status, 429)
            until_midnight = _seconds_until_utc_midnight()
            self.assertAlmostEqual(float(failure.park_seconds or 0), until_midnight, delta=15.0)
            stored = pool.accounts()[0]
            self.assertEqual(stored.state, "parked")
            self.assertAlmostEqual(
                float(stored.until or 0) - time.time(), until_midnight, delta=15.0,
            )
            with self.assertRaises(UpstreamError) as retry:
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                )
            self.assertEqual(retry.exception.failure.status, 429)
            self.assertGreater(float(retry.exception.failure.park_seconds or 0), 0.0)
            self.assertEqual(calls["n"], 1)
        finally:
            await server.close()

    async def test_transient_403_parks_but_invalid_token_401_burns(self) -> None:
        state = {"mode": "403", "calls": 0}

        async def chat(_request: web.Request) -> web.Response:
            state["calls"] += 1
            if state["mode"] == "403":
                return web.Response(
                    status=403,
                    text="<html><title>Just a moment...</title>Attention Required! | Cloudflare</html>",
                    content_type="text/html",
                )
            return web.json_response(
                {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]},
                status=401,
            )

        server = self._server(chat)
        await server.start_server()
        try:
            pool = self._pool(self._account())
            upstream = Upstream(pool, self._catalog(), base_url=str(server.make_url("")).rstrip("/"))
            with self.assertRaises(UpstreamError) as first:
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                )
            self.assertEqual(first.exception.failure.status, 429)
            self.assertGreaterEqual(float(first.exception.failure.park_seconds or 0), 850.0)
            stored = pool.accounts()[0]
            self.assertEqual(stored.state, "parked")
            self.assertFalse(stored.available())
            self.assertIn("Just a moment", stored.last_error or "")
            with self.assertRaises(UpstreamError):
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                )
            self.assertEqual(state["calls"], 1)

            self.assertEqual(pool.requeue(stored.id), 1)
            state["mode"] = "401"
            with self.assertRaises(UpstreamError) as second:
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                )
            self.assertEqual(second.exception.failure.status, 401)
            self.assertEqual(pool.accounts()[0].state, "burned")
            self.assertEqual(state["calls"], 2)
            self.assertIsNone(pool.acquire())
        finally:
            await server.close()

    async def test_malformed_200_parks_account_and_skips_retry(self) -> None:
        calls = {"n": 0}

        async def chat(_request: web.Request) -> web.Response:
            calls["n"] += 1
            return web.Response(status=200, text="<html>not json</html>", content_type="text/html")

        server = self._server(chat)
        await server.start_server()
        try:
            pool = self._pool(self._account())
            upstream = Upstream(pool, self._catalog(), base_url=str(server.make_url("")).rstrip("/"))
            with self.assertRaises(UpstreamError) as first:
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                )
            self.assertEqual(first.exception.failure.status, 502)
            self.assertIn("malformed", str(first.exception).lower())
            stored = pool.accounts()[0]
            self.assertEqual(stored.state, "parked")
            wait = float(stored.until or 0) - time.time()
            self.assertGreater(wait, TRANSIENT_PARK_S - 5.0)
            self.assertLessEqual(wait, TRANSIENT_PARK_S + 1.0)
            with self.assertRaises(UpstreamError) as second:
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                )
            self.assertEqual(second.exception.failure.status, 429)
            self.assertEqual(calls["n"], 1)
        finally:
            await server.close()

    async def test_network_error_parks_account_and_reports_502(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        pool = self._pool(self._account())
        upstream = Upstream(
            pool, self._catalog(), base_url=f"http://127.0.0.1:{port}", timeout_s=2.0,
        )
        with self.assertRaises(UpstreamError) as ctx:
            await upstream.complete(
                {"messages": [{"role": "user", "content": "hi"}]},
                ["@grt/qwen3.8-27b"],
            )
        self.assertEqual(ctx.exception.failure.status, 502)
        self.assertIn("network error", str(ctx.exception).lower())
        stored = pool.accounts()[0]
        self.assertEqual(stored.state, "parked")
        self.assertGreater(
            float(stored.until or 0), time.time() + TRANSIENT_PARK_S - 5.0,
        )

    async def test_stream_aclose_before_iteration_closes_upstream_session(self) -> None:
        async def chat(_request: web.Request) -> web.StreamResponse:
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(_request)
            await resp.write(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp

        server = self._server(chat)
        await server.start_server()
        try:
            pool = self._pool(self._account())
            upstream = Upstream(pool, self._catalog(), base_url=str(server.make_url("")).rstrip("/"))
            completion = await upstream.complete(
                {"messages": [{"role": "user", "content": "hi"}]},
                ["@grt/qwen3.8-27b"],
                stream=True,
            )
            chunks = completion.chunks
            self.assertIsNotNone(chunks)
            session = getattr(chunks, "_session", None)
            self.assertIsNotNone(session)
            self.assertFalse(session.closed)
            await chunks.aclose()  # type: ignore[union-attr]
            self.assertTrue(session.closed)
            self.assertEqual(pool.accounts()[0].uses, 0)
            self.assertEqual([piece async for piece in chunks], [])  # type: ignore[union-attr]
        finally:
            await server.close()

    async def test_200_error_envelope_is_classified_not_accepted(self) -> None:
        calls = {"n": 0}
        mode = {"value": "quota"}

        async def chat(_request: web.Request) -> web.Response:
            calls["n"] += 1
            if mode["value"] == "quota":
                return web.json_response({
                    "success": False,
                    "errors": [{
                        "code": 4006,
                        "message": "daily free allocation of 10,000 neurons exhausted",
                    }],
                }, status=200)
            if mode["value"] == "fault":
                return web.json_response({
                    "success": False,
                    "errors": [{"code": 5001, "message": "internal upstream fault"}],
                }, status=200)
            return web.json_response({"id": "x", "object": "chat.completion"}, status=200)

        server = self._server(chat)
        await server.start_server()
        try:
            pool = self._pool(self._account())
            upstream = Upstream(pool, self._catalog(), base_url=str(server.make_url("")).rstrip("/"))
            body = {"messages": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(UpstreamError) as first:
                await upstream.complete(body, ["@grt/qwen3.8-27b"])
            self.assertEqual(first.exception.failure.status, 429)
            self.assertAlmostEqual(
                float(first.exception.failure.park_seconds or 0),
                _seconds_until_utc_midnight(), delta=15.0,
            )
            stored = pool.accounts()[0]
            self.assertEqual(stored.state, "parked")
            with self.assertRaises(UpstreamError) as blocked:
                await upstream.complete(body, ["@grt/qwen3.8-27b"])
            self.assertEqual(blocked.exception.failure.status, 429)
            self.assertEqual(calls["n"], 1)

            self.assertEqual(pool.requeue(stored.id), 1)
            mode["value"] = "fault"
            with self.assertRaises(UpstreamError) as fault:
                await upstream.complete(body, ["@grt/qwen3.8-27b"])
            self.assertEqual(fault.exception.failure.status, 502)
            self.assertEqual(pool.accounts()[0].state, "parked")
            self.assertGreater(
                float(pool.accounts()[0].until or 0), time.time() + TRANSIENT_PARK_S - 5.0,
            )

            self.assertEqual(pool.requeue(stored.id), 1)
            mode["value"] = "choices"
            with self.assertRaises(UpstreamError) as missing:
                await upstream.complete(body, ["@grt/qwen3.8-27b"])
            self.assertEqual(missing.exception.failure.status, 502)
            self.assertIn("choices", str(missing.exception).lower())
            self.assertEqual(calls["n"], 3)
        finally:
            await server.close()

    async def test_stream_prefetch_error_event_fails_over_to_next_account(self) -> None:
        seen: list[str] = []

        async def chat(request: web.Request) -> web.StreamResponse:
            auth = request.headers.get("Authorization", "")
            seen.append(auth)
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            if auth.endswith("tok-one"):
                await resp.write(
                    b'data: {"error":{"message":"quota exceeded","type":"rate_limit"}}\n\n'
                )
            else:
                await resp.write(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
                await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp

        server = self._server(chat)
        await server.start_server()
        try:
            pool = Pool()
            pool.ensure_file()
            pool.add(Account(
                id="a1", email="a@b.c", password="x", api_token="tok-one",
                account_id="acct", added_at=1.0,
            ))
            pool.add(Account(
                id="a2", email="b@b.c", password="x", api_token="tok-two",
                account_id="acct", added_at=2.0,
            ))
            upstream = Upstream(pool, self._catalog(), base_url=str(server.make_url("")).rstrip("/"))
            completion = await upstream.complete(
                {"messages": [{"role": "user", "content": "hi"}]},
                ["@grt/qwen3.8-27b"],
                stream=True,
            )
            self.assertEqual(completion.account.id, "a2")
            chunks = completion.chunks
            self.assertIsNotNone(chunks)
            raw = b"".join([piece async for piece in chunks])  # type: ignore[union-attr]
            self.assertIn(b"ok", raw)
            self.assertEqual(len(seen), 2)
            by_id = {a.id: a for a in pool.accounts()}
            self.assertEqual(by_id["a1"].state, "parked")
            self.assertEqual(by_id["a2"].state, "healthy")
        finally:
            await server.close()

    async def test_stream_prefetch_timeout_parks_account(self) -> None:
        release = asyncio.Event()

        async def chat(request: web.Request) -> web.StreamResponse:
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await release.wait()
            return resp

        server = self._server(chat)
        await server.start_server()
        try:
            pool = self._pool(self._account())
            upstream = Upstream(
                pool, self._catalog(),
                base_url=str(server.make_url("")).rstrip("/"), timeout_s=0.5,
            )
            started = time.monotonic()
            with self.assertRaises(UpstreamError) as ctx:
                await upstream.complete(
                    {"messages": [{"role": "user", "content": "hi"}]},
                    ["@grt/qwen3.8-27b"],
                    stream=True,
                )
            elapsed = time.monotonic() - started
            self.assertEqual(ctx.exception.failure.status, 502)
            self.assertIn("timeout", str(ctx.exception).lower())
            self.assertLess(elapsed, 4.0)
            self.assertEqual(pool.accounts()[0].state, "parked")
        finally:
            release.set()
            await server.close()


class StoreHardeningTests(HardeningBase, unittest.TestCase):
    def test_pool_stats_and_requeue(self) -> None:
        pool = Pool()
        pool.ensure_file()
        now = time.time()
        items = [
            Account(id="h", api_token="t", account_id="a", state="healthy"),
            Account(id="p", api_token="t", account_id="a", state="parked", until=now + 120.0, last_error="rate limited"),
            Account(id="e", api_token="t", account_id="a", state="parked", until=now - 5.0, last_error="old window"),
            Account(id="b", api_token="t", account_id="a", state="burned", until=0.0, last_error="bad token"),
            Account(id="i", api_token="", account_id="a", state="healthy"),
        ]
        for item in items:
            pool.add(item)
        self.assertEqual(
            pool.stats(),
            {"total": 5, "healthy": 2, "parked": 1, "burned": 1, "invalid": 1},
        )
        self.assertEqual(pool.requeue("b"), 1)
        self.assertEqual(pool.requeue("b"), 0)
        restored = next(a for a in pool.accounts() if a.id == "b")
        self.assertEqual(restored.state, "healthy")
        self.assertIsNone(restored.until)
        self.assertIsNone(restored.last_error)
        self.assertEqual(pool.stats()["burned"], 0)
        self.assertEqual(pool.requeue("missing"), 0)
        self.assertEqual(pool.requeue(), 0)

        pool.burn("h", "bad token")
        pool.burn("e", "bad token")
        self.assertEqual(pool.requeue(burned_only=True), 2)
        stats = pool.stats()
        self.assertEqual(stats["burned"], 0)
        self.assertEqual(stats["healthy"], 3)
        self.assertEqual(stats["parked"], 1)
        self.assertEqual(stats["invalid"], 1)

    def test_pool_requeue_cli(self) -> None:
        pool = Pool()
        pool.ensure_file()
        pool.add(Account(
            id="cli-burn", api_token="t", account_id="a",
            state="burned", last_error="Authentication error",
        ))
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cmd_pool(["requeue", "cli-burn"])
        self.assertEqual(rc, 0)
        self.assertIn("account requeued", out.getvalue())
        self.assertEqual(Pool().accounts()[0].state, "healthy")

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cmd_pool(["requeue", "missing"])
        self.assertEqual(rc, 1)
        self.assertIn("no parked/burned account", err.getvalue())

    def test_account_from_dict_normalizes_parked_state(self) -> None:
        parked = Account.from_dict({
            "id": "p", "api_token": "t", "account_id": "a",
            "state": "parked", "until": None,
        })
        self.assertIsNotNone(parked.until)
        self.assertGreater(float(parked.until or 0), time.time() + 200.0)
        self.assertFalse(parked.available())

        odd = Account.from_dict({
            "id": "q", "api_token": "t", "account_id": "a", "state": "weird",
        })
        self.assertEqual(odd.state, "parked")
        self.assertFalse(odd.available())

        expired = Account.from_dict({
            "id": "r", "api_token": "t", "account_id": "a",
            "state": "parked", "until": time.time() - 1.0,
        })
        self.assertTrue(expired.available())

    def test_concurrent_pool_adds_do_not_lose_accounts(self) -> None:
        Pool().ensure_file()

        def add(i: int) -> None:
            Pool().add(Account(id=f"acc-{i}", api_token="t", account_id=f"acct{i}"))

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(add, range(24)))
        accounts = Pool().accounts()
        self.assertEqual(len(accounts), 24)
        self.assertEqual({a.id for a in accounts}, {f"acc-{i}" for i in range(24)})

    def test_concurrent_burnstore_writes_do_not_lose_routes(self) -> None:
        routes = [parse_proxy(f"http://127.0.0.1:{9100 + i}") for i in range(24)]

        def park(i: int) -> None:
            BurnStore().park_route(routes[i], f"probe failed {i}")

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(park, range(24)))
        data = BurnStore().load()
        self.assertEqual(len(data["routes"]), 24)
        for route in routes:
            self.assertIn(route.label, data["routes"])

    def test_slot_store_concurrent_load_and_atomic_save(self) -> None:
        store_dir = self.home / "store"
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda _: SlotStore(store_dir).load(), range(16)))
        self.assertEqual(len(results[0]), 4)
        for result in results:
            self.assertEqual(result, results[0])
        self.assertFalse(list(store_dir.glob(".slots-*")))

    def test_mail_store_concurrent_updates_do_not_lose_domains(self) -> None:
        def refuse(i: int) -> None:
            MailStore(0).refuse(f"d{i}.test")

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(refuse, range(20)))
        data = MailStore(0).load()
        self.assertEqual(len(data["refused_at"]), 20)
        self.assertEqual(len(data["cooled"]), 20)


class StreamCleanupTests(HardeningBase, unittest.IsolatedAsyncioTestCase):
    class _Request:
        headers: dict[str, str] = {}

        def __init__(self, body: bytes) -> None:
            self._body = body

        async def read(self) -> bytes:
            return self._body

    class _FailingResponse:
        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            pass

        async def prepare(self, request) -> None:  # noqa: ANN001
            raise ConnectionResetError("client gone")

    @staticmethod
    def _gateway(closed: list[bool]) -> Gateway:
        gateway = Gateway(Config())

        class _Chunks:
            def __init__(self) -> None:
                self._sent = False

            def __aiter__(self) -> "_Chunks":
                return self

            async def __anext__(self) -> bytes:
                if self._sent:
                    raise StopAsyncIteration
                self._sent = True
                return b'data: {"choices":[]}\n\n'

            async def aclose(self) -> None:
                closed.append(True)

        async def fake_execute(model, payload, stream=False):  # noqa: ANN001
            return Completion(stream=True, chunks=_Chunks(), model=model)

        gateway.execute = fake_execute  # type: ignore[method-assign]
        return gateway

    async def test_chat_prepare_failure_closes_upstream_stream(self) -> None:
        closed: list[bool] = []
        gateway = self._gateway(closed)
        body = json.dumps({
            "model": "@grt/qwen3.8-27b", "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8")
        with mock.patch.object(server_module.web, "StreamResponse", self._FailingResponse):
            with self.assertRaises(ConnectionResetError):
                await gateway.handle_chat(self._Request(body))
        self.assertEqual(closed, [True])

    async def test_messages_prepare_failure_closes_upstream_stream(self) -> None:
        closed: list[bool] = []
        gateway = self._gateway(closed)
        body = json.dumps({
            "model": "@grt/qwen3.8-27b", "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8")
        with mock.patch.object(server_module.web, "StreamResponse", self._FailingResponse):
            with self.assertRaises(ConnectionResetError):
                await gateway.handle_messages(self._Request(body))
        self.assertEqual(closed, [True])


class _FakeChunks:
    def __init__(self, closed: threading.Event) -> None:
        self._closed = closed

    def __aiter__(self) -> "_FakeChunks":
        return self

    async def __anext__(self) -> bytes:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._closed.set()


class RelayStreamCleanupTests(HardeningBase, unittest.TestCase):
    def _event_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()

        def shutdown() -> None:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2.0)
            if not thread.is_alive():
                loop.close()

        self.addCleanup(shutdown)
        return loop

    def test_relay_header_failure_closes_upstream_chunks(self) -> None:
        closed = threading.Event()
        loop = self._event_loop()

        class Engine:
            async def complete(self, model_id, payload, stream=False):  # noqa: ANN001
                return SimpleNamespace(chunks=_FakeChunks(closed))

        class Server:
            def __init__(self) -> None:
                self.loop = loop
                self.runtime = SimpleNamespace(engine=Engine())

            def submit(self, coro, timeout=60.0):  # noqa: ANN001
                return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

        class Handler:
            def __init__(self) -> None:
                self.server = Server()
                self.close_connection = False

            def send_response(self, code: int) -> None:
                raise ConnectionResetError("client gone")

            def send_header(self, key: str, value: str) -> None:
                pass

            def end_headers(self) -> None:
                pass

        with self.assertRaises(ConnectionResetError):
            RelayHandler._chat_stream(  # type: ignore[arg-type]
                Handler(), "m", {"messages": []}, IiiConfig(enabled=True),
            )
        self.assertTrue(closed.wait(2.0))

    def test_relay_client_disconnect_cancels_pump_and_closes_chunks(self) -> None:
        closed = threading.Event()
        loop = self._event_loop()

        class BlockingChunks:
            def __init__(self) -> None:
                self._first = True

            def __aiter__(self) -> "BlockingChunks":
                return self

            async def __anext__(self) -> bytes:
                if self._first:
                    self._first = False
                    return b'data: {"choices":[]}\n\n'
                await asyncio.Event().wait()
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self) -> None:
                closed.set()

        class Engine:
            async def complete(self, model_id, payload, stream=False):  # noqa: ANN001
                return SimpleNamespace(chunks=BlockingChunks())

        class Server:
            def __init__(self) -> None:
                self.loop = loop
                self.runtime = SimpleNamespace(engine=Engine())

            def submit(self, coro, timeout=60.0):  # noqa: ANN001
                return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

        class WFile:
            def write(self, data: bytes) -> None:
                raise ConnectionResetError("client gone")

            def flush(self) -> None:
                pass

        class Handler:
            def __init__(self) -> None:
                self.server = Server()
                self.close_connection = False
                self.wfile = WFile()

            def send_response(self, code: int) -> None:
                pass

            def send_header(self, key: str, value: str) -> None:
                pass

            def end_headers(self) -> None:
                pass

        with self.assertRaises(ConnectionResetError):
            RelayHandler._chat_stream(  # type: ignore[arg-type]
                Handler(), "m", {"messages": []}, IiiConfig(enabled=True),
            )
        self.assertTrue(closed.wait(2.0))


class DirectDeadlineHardeningTests(HardeningBase, unittest.TestCase):
    def test_read_http_response_body_enforces_total_deadline(self) -> None:
        class Trickle:
            def __init__(self) -> None:
                self.calls = 0

            def read1(self, _n: int) -> bytes:
                self.calls += 1
                time.sleep(0.01)
                return b"x"

        resp = Trickle()
        with self.assertRaises(TimeoutError):
            _read_http_response_body(None, resp, time.monotonic() + 0.05)  # type: ignore[arg-type]
        # Would be hundreds of calls if only the per-read socket timeout applied.
        self.assertLess(resp.calls, 40)

    def test_read_http_response_body_honours_error_limit(self) -> None:
        class Endless:
            def read1(self, n: int) -> bytes:
                return b"x" * n

        deadline = time.monotonic() + 5.0
        raw = _read_http_response_body(None, Endless(), deadline, limit=100)  # type: ignore[arg-type]
        self.assertEqual(raw, b"x" * 100)


class IiiQueueHardeningTests(HardeningBase, unittest.IsolatedAsyncioTestCase):
    async def test_direct_stream_queue_bounds_and_unblocks(self) -> None:
        cfg = IiiConfig(enabled=True, transport="direct", timeout_s=5)
        session = _DirectStreamSession(cfg, b"{}", None)
        for _ in range(_DIRECT_STREAM_QUEUE_MAX):
            session._put("line", b"x")
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)
        self.assertEqual(session.q.qsize(), _DIRECT_STREAM_QUEUE_MAX)

        blocked = asyncio.create_task(asyncio.to_thread(session._put, "line", b"y"))
        await asyncio.sleep(0.3)
        self.assertFalse(blocked.done())

        # Consuming one item hands its slot back and unblocks the worker.
        self.assertEqual(session.q.get_nowait(), ("line", b"x"))
        session.release_item()
        await asyncio.wait_for(blocked, timeout=2.0)
        await asyncio.sleep(0.05)
        self.assertEqual(session.q.qsize(), _DIRECT_STREAM_QUEUE_MAX)

        # Closing wakes a producer blocked on a full queue.
        blocked2 = asyncio.create_task(asyncio.to_thread(session._put, "line", b"z"))
        await asyncio.sleep(0.3)
        self.assertFalse(blocked2.done())
        await session.aclose()
        await asyncio.wait_for(blocked2, timeout=2.0)
        self.assertTrue(session.closed)


class CooldownStateHardeningTests(HardeningBase, unittest.TestCase):
    def _cfg(self) -> IiiConfig:
        return IiiConfig(
            enabled=True, transport="direct", timeout_s=5, persist_state=True,
            models_url="http://127.0.0.1:1/v1/models",
        )

    def test_cross_process_cooldown_merge_and_drop(self) -> None:
        cfg = self._cfg()
        a = IiiEngine(config_loader=lambda: cfg)
        b = IiiEngine(config_loader=lambda: cfg)
        now = time.time()
        a._cooldowns["direct"] = now + 300.0
        a._cooldown_reasons["direct"] = "gateway-limit"
        a._cooldown_limit["direct"] = True
        a._save_state(cfg)

        key = _route_key("socks5://127.0.0.1:8123")
        b._cooldowns[key] = now + 600.0
        b._cooldown_reasons[key] = "relay-limit"
        b._save_state(cfg)

        state = json.loads(a._state_path().read_text(encoding="utf-8"))["cooldowns"]
        self.assertEqual(set(state), {"direct", key})
        self.assertTrue(state["direct"]["limit"])
        self.assertEqual(state[key]["reason"], "relay-limit")

        # A third process picks up entries written after it was created.
        c = IiiEngine(config_loader=lambda: cfg)
        c._merge_state(cfg)
        self.assertIn(key, c._cooldowns)
        self.assertIn("direct", c._cooldowns)

        # Recovering one route drops only that key from the shared file.
        b._mark_success("socks5://127.0.0.1:8123", cfg)
        state2 = json.loads(a._state_path().read_text(encoding="utf-8"))["cooldowns"]
        self.assertEqual(set(state2), {"direct"})


class EgressHardeningTests(HardeningBase, unittest.IsolatedAsyncioTestCase):
    async def test_rotate_timeout_kills_child(self) -> None:
        script = self.home / "rotate.py"
        beats = self.home / "beats.txt"
        script.write_text(
            "import pathlib, time\n"
            f"p = pathlib.Path({str(beats)!r})\n"
            "while True:\n"
            "    with p.open('a') as fh:\n"
            "        fh.write('x')\n"
            "        fh.flush()\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        route = parse_proxy("socks5://127.0.0.1:25344")
        egress = Egress(BurnStore(self.home / "store"), routes=[route])
        old_script = os.environ.get("GRETONG_ROTATE_SCRIPT")
        os.environ["GRETONG_ROTATE_SCRIPT"] = str(script)
        try:
            with mock.patch.object(egress_module, "ROTATE_TIMEOUT_S", 0.35):
                ok = await egress.rotate(route)
            self.assertFalse(ok)
            self.assertTrue(beats.exists())
            size = beats.stat().st_size
            await asyncio.sleep(0.4)
            # If the child survived the timeout, it would keep writing beats.
            self.assertEqual(beats.stat().st_size, size)
        finally:
            if old_script is None:
                os.environ.pop("GRETONG_ROTATE_SCRIPT", None)
            else:
                os.environ["GRETONG_ROTATE_SCRIPT"] = old_script

    def test_burnstore_preserves_corrupt_file(self) -> None:
        store = BurnStore(self.home / "store")
        store.dir.mkdir(parents=True, exist_ok=True)
        corrupt = b'{"routes": [truncated'
        store.path.write_bytes(corrupt)
        self.assertEqual(
            store.load(), {"routes": {}, "networks": {}, "observed": {}},
        )
        backup = store.dir / "burned.json.corrupt"
        self.assertEqual(backup.read_bytes(), corrupt)
        store.park_route(parse_proxy("http://127.0.0.1:9999"), "probe failed")
        self.assertEqual(backup.read_bytes(), corrupt)
        self.assertIn("http://127.0.0.1:9999", BurnStore(self.home / "store").load()["routes"])


class HealthAndStreamHardeningTests(HardeningBase, unittest.IsolatedAsyncioTestCase):
    async def test_gateway_health_503_when_pool_fails(self) -> None:
        gateway = Gateway(Config())
        with mock.patch.object(gateway.pool, "stats", side_effect=RuntimeError("vault unreadable")):
            resp = await gateway.handle_health(None)  # type: ignore[arg-type]
        self.assertEqual(resp.status, 503)
        payload = json.loads(resp.text)
        self.assertEqual(payload["status"], "degraded")
        self.assertTrue(any("vault unreadable" in item for item in payload["errors"]))

    async def test_engine_health_probes_exits_concurrently(self) -> None:
        cfg = IiiConfig(enabled=True, transport="direct", timeout_s=1, persist_state=False)
        engine = IiiEngine(config_loader=lambda: cfg)

        async def slow(_url: str) -> bool:
            await asyncio.sleep(0.25)
            return True

        urls = [f"socks5://127.0.0.1:{9000 + i}" for i in range(4)]
        with mock.patch("gretong.iii.effective_exits", return_value=urls), \
                mock.patch.object(engine, "_tcp_alive", side_effect=slow):
            started = time.monotonic()
            health = await engine.health()
            elapsed = time.monotonic() - started
        self.assertEqual([item["up"] for item in health["exits"]], [True] * 4)
        self.assertLess(elapsed, 0.7)

    def test_relay_non_ascii_auth_rejected_cleanly(self) -> None:
        handler = object.__new__(RelayHandler)
        cfg = IiiConfig(enabled=True, relay_token="secret-token")
        handler.server = SimpleNamespace(runtime=SimpleNamespace(
            catalog=SimpleNamespace(config_loader=lambda: cfg),
        ))
        handler.headers = {"Authorization": "Bearer t\u00f8ken\u2603"}
        self.assertFalse(handler._authorized())
        handler.headers = {"Authorization": "Bearer secret-token"}
        self.assertTrue(handler._authorized())
        handler.headers = {"X-API-Key": "secret-token"}
        self.assertTrue(handler._authorized())

    async def test_gateway_anthropic_stream_error_is_not_a_clean_finish(self) -> None:
        class BrokenChunks:
            def __init__(self) -> None:
                self.sent = False

            def __aiter__(self) -> "BrokenChunks":
                return self

            async def __anext__(self) -> bytes:
                if not self.sent:
                    self.sent = True
                    return b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                raise RuntimeError("upstream broke mid-stream")

            async def aclose(self) -> None:
                pass

        class Capture:
            def __init__(self) -> None:
                self.data = b""

            async def write(self, chunk: bytes) -> None:
                self.data += chunk

        gateway = Gateway(Config())
        resp = Capture()
        result = Completion(stream=True, chunks=BrokenChunks(), model="@grt/qwen3.8-27b")
        await gateway._stream_anthropic(resp, "@grt/qwen3.8-27b", result)  # type: ignore[arg-type]
        text = resp.data.decode("utf-8")
        self.assertIn("event: error", text)
        self.assertIn("upstream broke mid-stream", text)
        self.assertIn("event: message_stop", text)
        self.assertNotIn("event: message_delta", text)


class RelayStreamErrorHardeningTests(HardeningBase, unittest.TestCase):
    def _event_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()

        def shutdown() -> None:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2.0)
            if not thread.is_alive():
                loop.close()

        self.addCleanup(shutdown)
        return loop

    def _server(self, loop: asyncio.AbstractEventLoop, chunks: object) -> SimpleNamespace:
        class Engine:
            async def complete(self, model_id, payload, stream=False):  # noqa: ANN001
                return SimpleNamespace(chunks=chunks)

        def submit(coro, timeout=60.0):  # noqa: ANN001
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)

        return SimpleNamespace(
            loop=loop,
            submit=submit,
            runtime=SimpleNamespace(engine=Engine()),
        )

    def _handler(self, server: SimpleNamespace, wfile: object) -> SimpleNamespace:
        handler = SimpleNamespace(
            server=server, close_connection=False, wfile=wfile,
            send_response=lambda code: None,
            send_header=lambda key, value: None,
            end_headers=lambda: None,
        )
        return handler

    def test_relay_health_returns_503_on_runtime_failure(self) -> None:
        captured: dict[str, object] = {}

        async def health() -> None:
            return None

        class Server:
            runtime = SimpleNamespace(
                engine=SimpleNamespace(health=health),
                catalog=SimpleNamespace(models=lambda: []),
            )

            def submit(self, coro, timeout=12.0):  # noqa: ANN001
                coro.close()
                raise RuntimeError("runtime down")

        handler = SimpleNamespace(
            server=Server(),
            _json=lambda status, payload: captured.update(status=status, payload=payload),
        )
        RelayHandler._health(handler)  # type: ignore[arg-type]
        self.assertEqual(captured["status"], 503)
        self.assertFalse(captured["payload"]["ok"])  # type: ignore[index]
        self.assertIn("runtime down", captured["payload"]["error"])  # type: ignore[index]

    def test_relay_stream_failure_emits_error_event(self) -> None:
        loop = self._event_loop()

        class FailingChunks:
            def __init__(self) -> None:
                self.sent = False

            def __aiter__(self) -> "FailingChunks":
                return self

            async def __anext__(self) -> bytes:
                if not self.sent:
                    self.sent = True
                    return b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                raise RuntimeError("upstream broke")

            async def aclose(self) -> None:
                pass

        class WFile:
            def __init__(self) -> None:
                self.data = b""

            def write(self, data: bytes) -> None:
                self.data += data

            def flush(self) -> None:
                pass

        wfile = WFile()
        handler = self._handler(self._server(loop, FailingChunks()), wfile)
        RelayHandler._chat_stream(  # type: ignore[arg-type]
            handler, "m", {"messages": []}, IiiConfig(enabled=True),
        )
        self.assertIn(b"hi", wfile.data)
        self.assertIn(b"RELAY_STREAM_FAILED", wfile.data)
        self.assertIn(b"upstream broke", wfile.data)

    def test_relay_stream_queue_applies_backpressure(self) -> None:
        loop = self._event_loop()
        produced = {"n": 0}
        total = 20
        gate = threading.Event()
        first_written = threading.Event()

        class ManyChunks:
            def __aiter__(self) -> "ManyChunks":
                return self

            async def __anext__(self) -> bytes:
                if produced["n"] >= total:
                    raise StopAsyncIteration
                produced["n"] += 1
                return b'data: {"choices":[]}\n\n'

            async def aclose(self) -> None:
                pass

        class WFile:
            def __init__(self) -> None:
                self.calls = 0
                self.data = b""

            def write(self, data: bytes) -> None:
                self.calls += 1
                if self.calls == 1:
                    first_written.set()
                    gate.wait(5.0)
                self.data += data

            def flush(self) -> None:
                pass

        wfile = WFile()
        handler = self._handler(self._server(loop, ManyChunks()), wfile)
        errors: list[BaseException] = []

        def run() -> None:
            try:
                RelayHandler._chat_stream(  # type: ignore[arg-type]
                    handler, "m", {"messages": []}, IiiConfig(enabled=True),
                )
            except BaseException as exc:  # pragma: no cover - defensive
                errors.append(exc)

        with mock.patch.object(relay_module, "STREAM_QUEUE_MAX", 2):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            try:
                self.assertTrue(first_written.wait(3.0))
                time.sleep(0.35)
                # 1 delivered + 2 queued + at most 1 waiting to be queued.
                self.assertLessEqual(produced["n"], 5)
                self.assertLess(produced["n"], total)
            finally:
                gate.set()
                worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(produced["n"], total)
        self.assertEqual(wfile.calls, total)


class _TorControlStub:
    """Minimal Tor control-port server for rotation tests."""

    def __init__(self, auth_reply: bytes = b"250 OK\r\n") -> None:
        self.auth_reply = auth_reply
        self.commands: list[str] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = int(self.sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2.0)
                fh = conn.makefile("rwb")
                try:
                    while True:
                        raw = fh.readline(4096)
                        if not raw:
                            break
                        command = raw.decode("utf-8", "replace").strip()
                        self.commands.append(command)
                        if command == "AUTHENTICATE":
                            fh.write(self.auth_reply)
                        elif command == "SIGNAL NEWNYM":
                            fh.write(b"250 OK\r\n")
                        else:
                            fh.write(b"510 Unrecognized command\r\n")
                        fh.flush()
                except OSError:
                    pass
                finally:
                    try:
                        fh.close()
                    except OSError:
                        pass

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class _LocalProxyStub:
    """Tiny local SOCKS5/HTTP proxy responder for discovery tests."""

    def __init__(self, handler) -> None:  # noqa: ANN001
        self.handler = handler
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.5)
        self.port = int(self.sock.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(1.5)
                try:
                    self.handler(conn)
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.5)


class LocalExitHardeningTests(HardeningBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        iii_module._LOCAL_EXIT_CACHE.clear()
        iii_module._LOCAL_PORT_CACHE.clear()
        self.addCleanup(iii_module._LOCAL_EXIT_CACHE.clear)
        self.addCleanup(iii_module._LOCAL_PORT_CACHE.clear)

    @staticmethod
    def _socks_stub() -> _LocalProxyStub:
        def handler(conn: socket.socket) -> None:
            if conn.recv(16) == b"\x05\x01\x00":
                conn.sendall(b"\x05\x00")
        return _LocalProxyStub(handler)

    @staticmethod
    def _http_stub(status: bytes = b"200 Connection established") -> _LocalProxyStub:
        def handler(conn: socket.socket) -> None:
            if conn.recv(4096).startswith(b"CONNECT "):
                conn.sendall(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n")
        return _LocalProxyStub(handler)

    @staticmethod
    def _closed_port() -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        sock.close()
        return port

    def test_config_and_env_for_local_methods(self) -> None:
        path = IiiConfig.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "include_tor": True,
            "include_usque": True,
            "tor_socks_url": "socks5h://127.0.0.1:19050/",
            "tor_control_url": "127.0.0.1:19051",
            "usque_exits": ["127.0.0.1:55102", "http://127.0.0.1:55102/"],
        }), encoding="utf-8")
        cfg = IiiConfig.load()
        self.assertTrue(cfg.include_tor)
        self.assertTrue(cfg.include_usque)
        self.assertEqual(cfg.tor_socks_url, "socks5h://127.0.0.1:19050")
        self.assertEqual(cfg.tor_control_url, "127.0.0.1:19051")
        self.assertEqual(cfg.usque_exits, ["http://127.0.0.1:55102"])
        data = cfg.to_dict()
        self.assertTrue(data["include_tor"])
        self.assertTrue(data["include_usque"])
        self.assertEqual(data["usque_exits"], ["http://127.0.0.1:55102"])

        env = {
            "III_INCLUDE_TOR": "0",
            "III_INCLUDE_USQUE": "1",
            "III_TOR_SOCKS": "socks5://127.0.0.1:19150",
            "III_TOR_CONTROL": "127.0.0.1:19151",
            "III_USQUE_EXITS": "http://127.0.0.1:6001, http://127.0.0.1:6001",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            loaded = IiiConfig.load()
        self.assertFalse(loaded.include_tor)
        self.assertTrue(loaded.include_usque)
        self.assertEqual(loaded.tor_socks_url, "socks5://127.0.0.1:19150")
        self.assertEqual(loaded.tor_control_url, "127.0.0.1:19151")
        self.assertEqual(loaded.usque_exits, ["http://127.0.0.1:6001"])

    async def test_effective_exits_discovers_working_tor_and_usque_only_when_enabled(self) -> None:
        tor = self._socks_stub()
        usque = self._http_stub()
        dead_tunnel = self._http_stub(b"503 Service Unavailable")
        self.addCleanup(tor.close)
        self.addCleanup(usque.close)
        self.addCleanup(dead_tunnel.close)
        tor_url = f"socks5h://127.0.0.1:{tor.port}"
        usque_url = f"http://127.0.0.1:{usque.port}"
        dead_url = f"http://127.0.0.1:{self._closed_port()}"
        tunnel_down_url = f"http://127.0.0.1:{dead_tunnel.port}"
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=False,
            include_tor=True, tor_socks_url=tor_url,
            include_usque=True, usque_exits=[usque_url, dead_url, tunnel_down_url, usque_url],
        )
        # Discovery is a fast TCP check: a listening local port is listed,
        # even if its tunnel is unhealthy; the async route probe below is
        # what rejects CONNECT 503 / stalled tunnels before an attempt.
        self.assertEqual(iii_module.effective_exits(cfg), [tor_url, usque_url, tunnel_down_url])
        engine = IiiEngine(config_loader=lambda: cfg)
        self.assertTrue(await engine._probe_route(cfg, tor_url))
        self.assertTrue(await engine._probe_route(cfg, usque_url))
        self.assertFalse(await engine._probe_route(cfg, tunnel_down_url))
        self.assertFalse(await engine._probe_route(cfg, dead_url))
        # Explicit exits are kept first and deduplicated against auto-discovery.
        cfg.exits = [usque_url]
        self.assertEqual(
            iii_module.effective_exits(cfg), [usque_url, tor_url, tunnel_down_url],
        )
        cfg.include_tor = False
        cfg.include_usque = False
        self.assertEqual(iii_module.effective_exits(cfg), [usque_url])
        # The legacy CLI lane never auto-adds SOCKS/HTTP local proxies.
        cfg_cli = IiiConfig(
            enabled=True, transport="cli", exits=[], include_warp=True,
            include_tor=True, tor_socks_url=tor_url,
            include_usque=True, usque_exits=[usque_url],
        )
        self.assertEqual(iii_module.effective_exits(cfg_cli), [])
        # Defaults stay off for determinism/privacy on machines without opt-in.
        self.assertFalse(IiiConfig().include_tor)
        self.assertFalse(IiiConfig().include_usque)

    async def test_tor_control_rotation_and_failure_are_reported(self) -> None:
        stub = _TorControlStub()
        self.addCleanup(stub.close)
        route = "socks5h://127.0.0.1:19050"
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[route], include_warp=False,
            tor_socks_url=route, tor_control_url=f"127.0.0.1:{stub.port}",
            rotate_on_limit=True, rotate_min_interval_s=0.0, persist_state=False,
        )
        engine = IiiEngine(config_loader=lambda: cfg)
        self.assertTrue(engine._rotation_possible(cfg, route))
        engine._cooldowns[route] = time.time() + 60.0
        rotated = await engine._maybe_rotate(cfg, route)
        self.assertEqual(rotated, route)
        self.assertEqual(stub.commands, ["AUTHENTICATE", "SIGNAL NEWNYM"])
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertEqual(engine.stats["rotation_failures"], 0)
        self.assertNotIn(route, engine._cooldowns)

        bad = _TorControlStub(auth_reply=b"515 Authentication required.\r\n")
        self.addCleanup(bad.close)
        cfg.tor_control_url = f"127.0.0.1:{bad.port}"
        engine._cooldowns[route] = time.time() + 60.0
        engine._last_rotate_at = 0.0
        engine._route_rotated_at.clear()
        self.assertIsNone(await engine._maybe_rotate(cfg, route))
        self.assertEqual(bad.commands, ["AUTHENTICATE"])
        self.assertEqual(engine.stats["rotation_failures"], 1)
        self.assertIn(route, engine._cooldowns)

        # Rotation is never offered for disabled rotation or the legacy CLI.
        cfg.rotate_on_limit = False
        self.assertFalse(engine._rotation_possible(cfg, route))
        cfg.rotate_on_limit = True
        cfg.transport = "cli"
        self.assertFalse(engine._rotation_possible(cfg, route))
