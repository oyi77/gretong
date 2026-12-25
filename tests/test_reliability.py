"""Reliability tests: Retry-After parsing, queue backpressure, state, fallback."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

os.environ.setdefault("GRETONG_HOME", tempfile.mkdtemp(prefix="grt-rel-home-"))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from gretong.catalog import Catalog  # noqa: E402
from gretong.config import Config  # noqa: E402
from gretong.iii import (  # noqa: E402
    IiiBusyError,
    IiiCatalog,
    IiiConfig,
    IiiEngine,
    IiiError,
    IiiRuntime,
    _format_cli_error_event,
    _limit_wait,
    classify_iii_error,
    effective_exits,
)
from gretong.paths import ensure_home  # noqa: E402
from gretong.relay import RelayServer, fallback_endpoint  # noqa: E402
from gretong.server import Gateway, GatewayError, create_app  # noqa: E402
from gretong.upstream import Completion, Upstream, UpstreamError, UpstreamFailure  # noqa: E402
from gretong.vault import Account, Pool  # noqa: E402

BIG = "big-pickle"
LIMIT_META = (
    "Free usage limit reached [iii:status=429;"
    "retry_after_ms=4200000;kind=provider.free-limit]"
)
_ENV_KEYS = (
    "GRETONG_III_FALLBACK", "GRETONG_WORKERS_FALLBACK", "III_DISABLED", "III_CLI", "III_PROFILE", "III_WORK",
    "III_EXITS", "III_TIMEOUT", "III_MAX_PARALLEL", "III_EXITS_FILE",
    "III_MAX_QUEUE", "III_QUEUE_TIMEOUT", "III_LIMIT_COOLDOWN", "III_PERSIST_STATE",
    "III_DIRECT_FIRST", "III_STRICT_MODELS", "III_VERIFY_CLI_MODELS",
    "III_FALLBACK_URL", "III_FALLBACK_MODEL", "III_FALLBACK_TOKEN", "III_FALLBACK_FIRST",
)


def fake_attempt(script):
    async def attempt(cfg, prompt, model_id, proxy, files=None):
        for kind, value in script(proxy, model_id):
            yield kind, value
    return attempt


class ReliabilityBase:
    def setUp(self) -> None:
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        self._saved_home = os.environ.get("GRETONG_HOME")
        self.home = Path(tempfile.mkdtemp(prefix="grt-rel-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        ensure_home()

    def tearDown(self) -> None:
        if self._saved_home is None:
            os.environ.pop("GRETONG_HOME", None)
        else:
            os.environ["GRETONG_HOME"] = self._saved_home
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)

    def _catalog(self, cfg: IiiConfig) -> IiiCatalog:
        catalog = IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: cfg,
        )
        catalog._write_cache({
            "fetched_at": time.time(),
            "source": "test",
            "models": [
                {"id": BIG, "name": "Big Pickle"},
                {"id": "muse-ember-1.1-free", "name": "Muse"},
            ],
        })
        return catalog


class RetryAfterParsingTests(unittest.TestCase):
    def test_cli_error_event_keeps_status_retry_and_kind(self) -> None:
        exact = {
            "type": "provider.free-limit",
            "message": "Free usage limit reached.",
            "status": 429,
            "response": {
                "body": json.dumps({
                    "type": "error",
                    "error": {"type": "FreeUsageLimitError", "message": "quota"},
                })
            },
            "retryAfterMs": 3954000,
        }
        encoded = _format_cli_error_event(exact)
        self.assertIn("retry_after_ms=3954000", encoded)
        self.assertIn("status=429", encoded)
        self.assertIn("kind=provider.free-limit", encoded)
        self.assertEqual(_limit_wait(encoded), 3954.0)
        self.assertAlmostEqual(_limit_wait('{"retryAfterMs":45000}'), 45.0)
        self.assertEqual(_limit_wait("free usage limit reached", 77.0), 77.0)
        self.assertIsNone(_limit_wait("boom", 77.0))
        # Body-only fallback (no top-level retryAfterMs).
        encoded_body = _format_cli_error_event({
            "message": "Free usage limit reached.",
            "response": {"body": '{"type":"error","error":{"type":"FreeUsageLimitError"},"retryAfterMs":123000}'},
        })
        self.assertEqual(_limit_wait(encoded_body), 123.0)
        body_only = _format_cli_error_event({"message": "x", "response": {"body": "FreeUsageLimitError"}})
        self.assertIn("status=429", body_only)

    def test_classify_limits_busy_and_generic(self) -> None:
        status, code, kind, _message, ra = classify_iii_error(IiiError("x", retry_after_s=12.0, limit=True))
        self.assertEqual((status, code, kind), (429, "rate_limit_exceeded", "rate_limit_error"))
        self.assertEqual(ra, 12.0)
        busy = IiiBusyError("III queue is full", retry_after_s=2.0)
        status, code, _kind, message, ra = classify_iii_error(busy)
        self.assertEqual((status, code, ra), (429, "rate_limit_exceeded", 2.0))
        self.assertIn("queue", message)
        status, code, _kind, _msg, _ra = classify_iii_error("every exit route is cooling down")
        self.assertEqual((status, code), (503, "iii_unavailable"))


class EngineReliabilityTests(ReliabilityBase, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        ReliabilityBase.setUp(self)

    async def asyncTearDown(self) -> None:
        ReliabilityBase.tearDown(self)

    async def test_limit_uses_retry_after_ms_and_all_cooling_is_429(self) -> None:
        cfg = IiiConfig(enabled=True, exits=[], verify_cli_models=False, timeout_s=30, limit_cooldown_s=300.0)
        calls: list[str | None] = []

        def script(proxy, model_id):
            calls.append(proxy)
            return [("error", LIMIT_META)]

        engine = IiiEngine(self._catalog(cfg), config_loader=lambda: cfg, attempt_fn=fake_attempt(script))
        with self.assertRaises(IiiError) as first:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        cd = engine.cooldowns()["direct"]
        self.assertGreaterEqual(cd["seconds_remaining"], 4000.0)
        self.assertNotIn("[iii:", cd["reason"])
        self.assertEqual(classify_iii_error(first.exception)[0], 429)
        self.assertGreaterEqual(first.exception.retry_after_s or 0, 4000.0)
        self.assertTrue(first.exception.limit)

        with self.assertRaises(IiiError) as second:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(calls, [None])  # no CLI attempt while cooling
        self.assertIn("cooling down", str(second.exception))
        self.assertTrue(second.exception.limit)
        self.assertGreaterEqual(second.exception.retry_after_s or 0, 4000.0)
        self.assertEqual(classify_iii_error(second.exception)[0], 429)

    async def test_cooldown_state_survives_engine_restart(self) -> None:
        cfg = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            persist_state=True, direct_cooldown_s=60.0,
        )
        meta = "free usage limit reached [iii:status=429;retry_after_ms=600000;kind=provider.free-limit]"
        engine1 = IiiEngine(
            self._catalog(cfg), config_loader=lambda: cfg,
            attempt_fn=fake_attempt(lambda proxy, model: [("error", meta)]),
        )
        with self.assertRaises(IiiError):
            await engine1.complete("@grt/iii/" + BIG, {"messages": []})
        self.assertTrue((self.home / "store" / "iii-cooldowns.json").is_file())

        calls: list[Any] = []

        def would_succeed(proxy, model):
            calls.append(proxy)
            return [("text", "ok")]

        engine2 = IiiEngine(self._catalog(cfg), config_loader=lambda: cfg, attempt_fn=fake_attempt(would_succeed))
        with self.assertRaises(IiiError) as ctx:
            await engine2.complete("@grt/iii/" + BIG, {"messages": []})
        self.assertEqual(calls, [])
        self.assertGreaterEqual(ctx.exception.retry_after_s or 0, 500.0)
        self.assertTrue(ctx.exception.limit)

    async def test_bounded_queue_rejects_and_times_out(self) -> None:
        async def slow_attempt(cfg, prompt, model_id, proxy, files=None):
            started.set()
            await release.wait()
            yield ("text", "ok")

        cfg = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            max_parallel=1, max_queue=0, queue_timeout_s=0.05,
        )
        started = asyncio.Event()
        release = asyncio.Event()
        engine = IiiEngine(self._catalog(cfg), config_loader=lambda: cfg, attempt_fn=slow_attempt)
        first = asyncio.create_task(engine.complete("@grt/iii/" + BIG, {"messages": []}))
        await asyncio.wait_for(started.wait(), timeout=2)
        with self.assertRaises(IiiBusyError) as busy:
            await engine.complete("@grt/iii/" + BIG, {"messages": []})
        self.assertEqual(classify_iii_error(busy.exception)[0], 429)
        self.assertEqual(engine.stats["active"], 1)
        release.set()
        got = await asyncio.wait_for(first, timeout=2)
        self.assertEqual(got.data["choices"][0]["message"]["content"], "ok")
        self.assertEqual(engine.stats["active"], 0)
        self.assertEqual(engine._waiting, 0)

        # With one queue slot the waiter times out promptly when saturated.
        cfg2 = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            max_parallel=1, max_queue=1, queue_timeout_s=0.08,
        )
        started.clear()
        release.clear()
        engine2 = IiiEngine(self._catalog(cfg2), config_loader=lambda: cfg2, attempt_fn=slow_attempt)
        first2 = asyncio.create_task(engine2.complete("@grt/iii/" + BIG, {"messages": []}))
        await asyncio.wait_for(started.wait(), timeout=2)
        t0 = time.time()
        with self.assertRaises(IiiBusyError):
            await engine2.complete("@grt/iii/" + BIG, {"messages": []})
        self.assertLess(time.time() - t0, 1.0)
        release.set()
        await asyncio.wait_for(first2, timeout=2)
        self.assertEqual(engine2._waiting, 0)

    async def test_exit_file_merge_and_cancel_safety(self) -> None:
        exit_file = self.home / "exits.txt"
        exit_file.write_text(
            "# paid/residential http proxies\n127.0.0.1:18123\nhttp://127.0.0.1:18125/\nhttp://127.0.0.1:18123\n",
            encoding="utf-8",
        )
        cfg = IiiConfig(
            enabled=True, exits=["http://127.0.0.1:18121"], exit_file=str(exit_file),
            verify_cli_models=False, timeout_s=30, max_parallel=1,
        )
        self.assertEqual(
            effective_exits(cfg),
            ["http://127.0.0.1:18121", "http://127.0.0.1:18123", "http://127.0.0.1:18125"],
        )
        # A cancelled streaming attempt must release its slot.
        async def slow_stream(cfg_, prompt, model_id, proxy, files=None):
            try:
                await asyncio.sleep(30)
                yield ("text", "late")
            finally:
                pass

        engine = IiiEngine(self._catalog(cfg), config_loader=lambda: cfg, attempt_fn=slow_stream)
        engine._probe_cache["http://127.0.0.1:18121"] = (time.time() + 30, True)
        engine._probe_cache["http://127.0.0.1:18123"] = (time.time() + 30, True)
        engine._probe_cache["http://127.0.0.1:18125"] = (time.time() + 30, True)
        task = asyncio.create_task(engine.complete("@grt/iii/" + BIG, {"messages": []}, stream=True))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(engine._waiting, 0)
        self.assertTrue(engine._semaphore(cfg).locked() is False)


class RelayFallbackTests(ReliabilityBase, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        received: list[dict[str, Any]] = []

        class StubHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: A003
                return

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                received.append(body)
                if body.get("stream"):
                    payload = (
                        b'data: {"id":"c1","object":"chat.completion.chunk","model":"stub","choices":'
                        b'[{"index":0,"delta":{"content":"fallback-stream"},"finish_reason":null}]}\n\n'
                        b"data: [DONE]\n\n"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = json.dumps({
                    "id": "c1", "object": "chat.completion", "model": body.get("model"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "fallback-ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.received = received
        self.stub = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.stub_thread = threading.Thread(target=self.stub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.stub_thread.start()
        self.stub_url = f"http://127.0.0.1:{self.stub.server_address[1]}/v1"
        self.cfg = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            cli=str(self.home / "missing-cli.exe"),
            fallback_base_url=self.stub_url, fallback_model="@grt/qwen3.8-27b",
            persist_state=False,
        )
        self.cfg.save()
        self.catalog = self._catalog(self.cfg)

    def tearDown(self) -> None:
        self.stub.shutdown()
        self.stub.server_close()
        self.stub_thread.join(timeout=5)
        super().tearDown()

    @staticmethod
    def _http(url: str, payload: dict[str, Any] | None = None, timeout: float = 20.0):
        import urllib.error
        import urllib.request
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _start(self, script) -> tuple[RelayServer, threading.Thread, int]:
        engine = IiiEngine(self.catalog, config_loader=lambda: self.cfg, attempt_fn=fake_attempt(script))
        runtime = IiiRuntime(catalog=self.catalog, engine=engine)
        server = RelayServer(("127.0.0.1", 0), runtime)
        server.start_loop()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        return server, thread, int(server.server_address[1])

    @staticmethod
    def _stop(server: RelayServer, thread: threading.Thread) -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        server.stop_loop()

    def test_fallback_json_stream_and_retry_after_header(self) -> None:
        self.assertEqual(fallback_endpoint("http://127.0.0.1:1"), "http://127.0.0.1:1/v1/chat/completions")
        self.assertEqual(fallback_endpoint("http://127.0.0.1:1/v1"), "http://127.0.0.1:1/v1/chat/completions")

        server, thread, port = self._start(lambda proxy, model: [("error", LIMIT_META)])
        base = f"http://127.0.0.1:{port}"
        try:
            status, headers, body = self._http(base + "/v1/chat/completions", {
                "model": BIG, "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "fallback-ok")
            self.assertEqual(self.received[-1]["model"], "@grt/qwen3.8-27b")

            status, headers, body = self._http(base + "/v1/chat/completions", {
                "model": BIG, "messages": [{"role": "user", "content": "hi"}], "stream": True,
            })
            self.assertEqual(status, 200)
            text = body.decode("utf-8")
            self.assertIn("fallback-stream", text)
            self.assertIn("[DONE]", text)
            self.assertEqual(self.received[-1]["model"], "@grt/qwen3.8-27b")
        finally:
            self._stop(server, thread)

    def test_fallback_first_prefers_gateway_then_engine(self) -> None:
        self.cfg.fallback_first = True
        server, thread, port = self._start(lambda proxy, model: [("text", "cli-ok")])
        base = f"http://127.0.0.1:{port}"
        try:
            engine = server.runtime.engine
            status, _headers, body = self._http(base + "/v1/chat/completions", {
                "model": BIG, "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "fallback-ok")
            self.assertEqual(engine.stats.get("requests", 0), 0)

            status, _headers, body = self._http(base + "/v1/chat/completions", {
                "model": BIG, "messages": [{"role": "user", "content": "hi"}], "stream": True,
            })
            self.assertEqual(status, 200)
            self.assertIn("fallback-stream", body.decode("utf-8"))
            self.assertEqual(engine.stats.get("requests", 0), 0)

            # When the gateway lane is down the request falls through to III.
            self.cfg.fallback_base_url = "http://127.0.0.1:1/v1"
            status, _headers, body = self._http(base + "/v1/chat/completions", {
                "model": BIG, "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "cli-ok")
            self.assertEqual(engine.stats.get("requests", 0), 1)
        finally:
            self._stop(server, thread)

    def test_retry_after_header_when_no_fallback_configured(self) -> None:
        self.cfg.fallback_base_url = ""
        server, thread, port = self._start(
            lambda proxy, model: [("error", "free usage limit reached [iii:status=429;retry_after_ms=120000;kind=provider.free-limit]")]
        )
        base = f"http://127.0.0.1:{port}"
        try:
            status, headers, body = self._http(base + "/v1/chat/completions", {"model": BIG, "messages": []})
            self.assertEqual(status, 429)
            retry = headers.get("Retry-After") or headers.get("retry-after")
            self.assertIsNotNone(retry)
            self.assertGreaterEqual(int(retry), 118)
            status, headers, body = self._http(base + "/v1/chat/completions", {"model": BIG, "messages": []})
            self.assertEqual(status, 429)
            retry = headers.get("Retry-After") or headers.get("retry-after")
            self.assertIsNotNone(retry)
            self.assertGreaterEqual(int(retry), 100)
        finally:
            self._stop(server, thread)


class GatewayFallbackTests(ReliabilityBase, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        ReliabilityBase.setUp(self)

    async def asyncTearDown(self) -> None:
        ReliabilityBase.tearDown(self)

    async def test_gateway_auto_fallback_to_workers_model_and_headers(self) -> None:
        cfg = Config(
            farming_enabled=False,
            iii_fallback_models=["@grt/qwen3.8-27b"],
        )
        # Persist the gateway config so Gateway.config() reloads it.
        cfg.save()
        Catalog().seed()
        iii_cfg = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            cli=str(self.home / "fake-cli.exe"),
            persist_state=False,
        )
        (self.home / "fake-cli.exe").write_text("x", encoding="utf-8")
        iii_cfg.save()
        catalog = self._catalog(iii_cfg)
        engine = IiiEngine(
            catalog, config_loader=lambda: iii_cfg,
            attempt_fn=fake_attempt(lambda proxy, model: [("error", LIMIT_META)]),
        )
        runtime = IiiRuntime(catalog=catalog, engine=engine)
        gw = Gateway(cfg, runtime)
        seen: list[Any] = []

        async def fake_upstream(payload, names, stream=False):
            seen.append((names, stream))
            if stream:
                async def chunks():
                    yield b'data: {"choices":[{"delta":{"content":"fb"}}]}\n\n'
                    yield b"data: [DONE]\n\n"
                return Completion(stream=True, chunks=chunks(), model=names[0])
            return Completion(stream=False, data={
                "id": "fb1", "object": "chat.completion", "model": names[0],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "fb"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }, model=names[0])

        gw.upstream.complete = fake_upstream  # type: ignore[method-assign]
        result = await gw.execute("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]}, stream=False)
        self.assertEqual(result.data["choices"][0]["message"]["content"], "fb")
        self.assertEqual(seen[-1], (["@grt/qwen3.8-27b"], False))

        result = await gw.execute("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]}, stream=True)
        self.assertTrue(result.stream)
        self.assertEqual(seen[-1], (["@grt/qwen3.8-27b"], True))

        # Without fallback the gateway returns 429 + Retry-After over HTTP.
        cfg.iii_fallback_models = []
        cfg.save()
        app = create_app(cfg, runtime)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            r = await client.post("/v1/chat/completions", json={
                "model": "@grt/iii/" + BIG,
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(r.status, 429)
            self.assertGreaterEqual(int(r.headers.get("Retry-After", "0")), 1000)
            body = json.loads(await r.text())
            self.assertEqual(body["error"]["code"], "rate_limit_exceeded")
        finally:
            await client.close()

    async def test_workers_failure_falls_back_to_iii_and_429_retry(self) -> None:
        cfg = Config(farming_enabled=False, workers_fallback_model="@grt/iii/big-pickle")
        cfg.save()
        Catalog().seed()
        iii_cfg = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            cli=str(self.home / "fake-cli.exe"), persist_state=False,
        )
        (self.home / "fake-cli.exe").write_text("x", encoding="utf-8")
        iii_cfg.save()
        catalog = self._catalog(iii_cfg)
        engine = IiiEngine(
            catalog, config_loader=lambda: iii_cfg,
            attempt_fn=fake_attempt(lambda proxy, model: [("text", "iii-fb")]),
        )
        runtime = IiiRuntime(catalog=catalog, engine=engine)
        gw = Gateway(cfg, runtime)

        async def workers_down(payload, names, stream=False):
            raise UpstreamError(UpstreamFailure(503, "no account in the pool is available right now"))

        gw.upstream.complete = workers_down  # type: ignore[method-assign]
        result = await gw.execute("@grt/qwen3.8-27b", {"messages": [{"role": "user", "content": "hi"}]}, stream=False)
        self.assertEqual(result.data["choices"][0]["message"]["content"], "iii-fb")

        async def workers_limited(payload, names, stream=False):
            raise UpstreamError(UpstreamFailure(429, "rate limited", retryable=True, park_seconds=42.0))

        cfg.workers_fallback_model = ""
        cfg.save()
        gw2 = Gateway(cfg, runtime)
        gw2.upstream.complete = workers_limited  # type: ignore[method-assign]
        with self.assertRaises(GatewayError) as ctx:
            await gw2.execute("@grt/qwen3.8-27b", {"messages": []}, stream=False)
        self.assertEqual(ctx.exception.status, 429)
        self.assertAlmostEqual(float(ctx.exception.retry_after_s or 0), 42.0, places=1)

    async def test_all_parked_pool_reports_429_with_wait(self) -> None:
        Catalog().seed()
        pool = Pool()
        pool.add(Account(
            id="parked-1", email="a@b.c", password="x", api_token="tok",
            account_id="acct", state="parked", until=time.time() + 90.0,
        ))
        upstream = Upstream(pool, Catalog())
        with self.assertRaises(UpstreamError) as ctx:
            await upstream.complete(
                {"messages": [{"role": "user", "content": "hi"}]},
                ["@grt/qwen3.8-27b"],
            )
        self.assertEqual(ctx.exception.failure.status, 429)
        self.assertTrue(80.0 <= float(ctx.exception.failure.park_seconds or 0) <= 91.0)


def load_tests(loader, tests, pattern):  # noqa: ANN001
    suite = unittest.TestSuite()
    for case in (
        RetryAfterParsingTests, EngineReliabilityTests, RelayFallbackTests, GatewayFallbackTests,
    ):
        suite.addTests(loader.loadTestsFromTestCase(case))
    return suite
