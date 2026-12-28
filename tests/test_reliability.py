"""Reliability tests: Retry-After parsing, queue backpressure, state, fallback."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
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
    DEFAULT_IMPERSONATE_TARGETS,
    IiiBusyError,
    IiiCatalog,
    IiiCompletion,
    IiiConfig,
    IiiEngine,
    IiiError,
    IiiRuntime,
    _curl_argv,
    _direct_headers,
    _format_cli_error_event,
    _is_failover_error,
    _is_rotation_transport_error,
    _limit_wait,
    _sanitize_upstream_headers,
    classify_iii_error,
    curl_impersonate_path,
    effective_exits,
    warp_exit_urls,
)
from gretong.paths import ensure_home  # noqa: E402
from gretong.relay import RelayServer, fallback_endpoint  # noqa: E402
from gretong.server import GATEWAY_KEY, Gateway, GatewayError, create_app  # noqa: E402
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
    "III_FALLBACK_URL", "III_FALLBACK_MODEL", "III_FALLBACK_MODELS", "III_FALLBACK_TOKEN", "III_FALLBACK_FIRST",
    "GRETONG_WORKERS_FALLBACKS",
    "III_TRANSPORT", "III_DIRECT_USER_AGENT",
    "III_INCLUDE_WARP", "III_ROTATE_ON_LIMIT", "III_ROTATE_SCRIPT",
    "III_ROTATE_TIMEOUT", "III_ROTATE_MIN_INTERVAL", "III_ROTATE_MAX_PER_REQUEST",
    "GRETONG_ROTATE_SCRIPT", "III_EXIT_POLICY", "III_EXIT_WEIGHTS",
    "III_ROTATE_HEADERS", "III_CURL_IMPERSONATE", "III_CURL_IMPERSONATE_TARGET",
    "III_CURL_IMPERSONATE_TARGETS", "III_LIMIT_RETRY_WINDOW",
    "III_LIMIT_RETRY_INTERVAL", "III_DOUBLE_LAYER_SCRIPT", "CURL_IMPERSONATE",
    "III_IP_FALLBACKS", "III_IP_FALLBACK_PROVIDERS", "III_IP_FALLBACK_EXITS",
    "III_IP_FALLBACK_MIN_INTERVAL", "III_IP_FALLBACK_TIMEOUT",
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

    def test_explicit_iii_model_bypasses_workers_first(self) -> None:
        self.cfg.fallback_first = True
        server, thread, port = self._start(lambda proxy, model: [("text", "cli-ok")])
        base = f"http://127.0.0.1:{port}"
        try:
            engine = server.runtime.engine
            for model in ("@grt/iii/" + BIG, "iii/" + BIG, "opencode/" + BIG, "oc/" + BIG):
                status, _headers, body = self._http(base + "/v1/chat/completions", {
                    "model": model, "messages": [{"role": "user", "content": "hi"}],
                })
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "cli-ok")
            status, _headers, body = self._http(base + "/v1/chat/completions", {
                "model": "@grt/iii/" + BIG, "messages": [{"role": "user", "content": "hi"}], "stream": True,
            })
            self.assertEqual(status, 200)
            text = body.decode("utf-8")
            self.assertIn("cli-ok", text)
            self.assertIn("[DONE]", text)
            # Workers-first was never invoked for any explicit III model.
            self.assertEqual(self.received, [])
            self.assertEqual(engine.stats.get("requests", 0), 5)
        finally:
            self._stop(server, thread)

    def test_explicit_iii_error_does_not_fall_back_to_workers(self) -> None:
        self.cfg.fallback_first = True
        self.cfg.include_ip_fallbacks = False
        self.cfg.rotate_on_limit = False
        server, thread, port = self._start(lambda proxy, model: [("error", LIMIT_META)])
        base = f"http://127.0.0.1:{port}"
        try:
            engine = server.runtime.engine
            status, _headers, body = self._http(base + "/v1/chat/completions", {
                "model": "@grt/iii/" + BIG, "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 429)
            self.assertEqual(json.loads(body)["error"]["code"], "rate_limit_exceeded")
            self.assertEqual(self.received, [])
            self.assertEqual(engine.stats.get("requests", 0), 1)
        finally:
            self._stop(server, thread)

    def test_fallback_models_list_tries_each_until_one_succeeds(self) -> None:
        def respond(handler, body, requests):
            if body.get("model") == "@grt/qwen3.8-27b":
                _send_json(handler, 429, {"error": {"message": "pool busy", "type": "rate_limit_error"}})
                return
            _send_json(handler, 200, {
                "id": "c2", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "gemma-ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

        stub, stub_thread, base, requests = _start_mock(respond)
        self.cfg.fallback_first = True
        self.cfg.fallback_base_url = base + "/v1"
        self.cfg.fallback_model = "@grt/qwen3.8-27b"
        self.cfg.fallback_models = ["@grt/qwen3.8-27b", "@grt/gemma-4-26b-a4b-it"]
        self.cfg.save()
        loaded = IiiConfig.load()
        self.assertEqual(loaded.fallback_models, ["@grt/qwen3.8-27b", "@grt/gemma-4-26b-a4b-it"])
        server, thread, port = self._start(lambda proxy, model: [("text", "direct")])
        try:
            status, _headers, body = self._http(f"http://127.0.0.1:{port}/v1/chat/completions", {
                "model": BIG, "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "gemma-ok")
            self.assertEqual(
                [r["body"]["model"] for r in requests],
                ["@grt/qwen3.8-27b", "@grt/gemma-4-26b-a4b-it"],
            )
            self.assertEqual(server.runtime.engine.stats.get("requests", 0), 0)
        finally:
            self._stop(server, thread)
            stub.shutdown()
            stub.server_close()
            stub_thread.join(timeout=5)

    def test_fallback_stream_error_event_falls_through_to_direct(self) -> None:
        # The gateway reports stream failures as an SSE error event with HTTP
        # 200.  The relay must not commit that as success: it should try the
        # next fallback model and then the direct III lane.
        def respond(handler, body, requests):
            if body.get("stream"):
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.end_headers()
                handler.wfile.write(
                    b'data: {"error":{"message":"gateway exhausted","type":"rate_limit_error",'
                    b'"code":"rate_limit_exceeded"}}\n\n'
                )
                handler.wfile.flush()
                return
            _send_json(handler, 429, {"error": {"message": "gateway exhausted"}})

        stub, stub_thread, base, requests = _start_mock(respond)
        self.cfg.fallback_first = True
        self.cfg.fallback_base_url = base + "/v1"
        self.cfg.fallback_model = "@grt/qwen3.8-27b"
        self.cfg.fallback_models = ["@grt/qwen3.8-27b", "@grt/gemma-4-26b-a4b-it"]
        server, thread, port = self._start(lambda proxy, model: [("text", "direct-stream-ok")])
        try:
            status, _headers, body = self._http(f"http://127.0.0.1:{port}/v1/chat/completions", {
                "model": BIG, "messages": [{"role": "user", "content": "hi"}], "stream": True,
            })
            self.assertEqual(status, 200)
            text = body.decode("utf-8")
            self.assertIn("direct-stream-ok", text)
            self.assertNotIn("gateway exhausted", text)
            self.assertEqual(
                [r["body"]["model"] for r in requests],
                ["@grt/qwen3.8-27b", "@grt/gemma-4-26b-a4b-it"],
            )
            self.assertEqual(server.runtime.engine.stats.get("requests", 0), 1)
        finally:
            self._stop(server, thread)
            stub.shutdown()
            stub.server_close()
            stub_thread.join(timeout=5)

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

    async def test_gateway_keeps_iii_429_when_workers_lane_is_503(self) -> None:
        cfg = Config(farming_enabled=False, iii_fallback_models=["@grt/qwen3.8-27b"])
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
            attempt_fn=fake_attempt(lambda proxy, model: [("error", LIMIT_META)]),
        )
        runtime = IiiRuntime(catalog=catalog, engine=engine)
        gw = Gateway(cfg, runtime)

        async def workers_down(payload, names, stream=False):
            raise UpstreamError(UpstreamFailure(503, "no account in the pool is available right now"))

        gw.upstream.complete = workers_down  # type: ignore[method-assign]
        with self.assertRaises(GatewayError) as ctx:
            await gw.execute("@grt/iii/" + BIG, {"messages": []}, stream=False)
        self.assertEqual(ctx.exception.status, 429)
        self.assertGreaterEqual(float(ctx.exception.retry_after_s or 0), 1000)

    async def test_workers_failure_tries_multiple_iii_fallbacks(self) -> None:
        cfg = Config(
            farming_enabled=False,
            workers_fallback_model="@grt/iii/muse-ember-1.1-free",
            workers_fallback_models=["@grt/iii/big-pickle", "@grt/iii/muse-ember-1.1-free"],
        )
        cfg.save()
        self.assertEqual(
            Config.load().workers_fallback_models,
            ["@grt/iii/big-pickle", "@grt/iii/muse-ember-1.1-free"],
        )
        Catalog().seed()
        iii_cfg = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            cli=str(self.home / "fake-cli.exe"), persist_state=False,
        )
        (self.home / "fake-cli.exe").write_text("x", encoding="utf-8")
        iii_cfg.save()
        seen: list[str] = []
        catalog = self._catalog(iii_cfg)
        engine = IiiEngine(catalog, config_loader=lambda: iii_cfg)
        runtime = IiiRuntime(catalog=catalog, engine=engine)
        gw = Gateway(cfg, runtime)
        self.assertEqual(
            gw._workers_fallbacks(cfg),
            ["@grt/iii/" + BIG, "@grt/iii/muse-ember-1.1-free"],
        )

        async def workers_down(payload, names, stream=False):
            raise UpstreamError(UpstreamFailure(503, "no account in the pool is available right now"))

        async def fallback_complete(public_model, payload, stream=False):
            seen.append(public_model)
            if public_model == "@grt/iii/" + BIG:
                raise IiiError("model gone")
            return IiiCompletion(
                stream=False,
                data={
                    "id": "iii-fb2", "object": "chat.completion", "model": public_model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "iii-second"}, "finish_reason": "stop"}],
                },
                model=public_model,
            )

        engine.complete = fallback_complete  # type: ignore[method-assign]
        gw.upstream.complete = workers_down  # type: ignore[method-assign]
        result = await gw.execute("@grt/qwen3.8-27b", {"messages": [{"role": "user", "content": "hi"}]}, stream=False)
        self.assertEqual(result.data["choices"][0]["message"]["content"], "iii-second")
        self.assertEqual(seen[:2], ["@grt/iii/" + BIG, "@grt/iii/muse-ember-1.1-free"])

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


def _send_json(handler: BaseHTTPRequestHandler, status: int, obj: Any, headers: dict[str, str] | None = None) -> None:
    data = json.dumps(obj).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(data)


def _send_sse(handler: BaseHTTPRequestHandler, events: list[Any]) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    for event in events:
        chunk = event if isinstance(event, bytes) else (
            "data: " + json.dumps(event, separators=(",", ":")) + "\n\n"
        ).encode("utf-8")
        handler.wfile.write(chunk)
        handler.wfile.flush()


def _start_mock(respond):  # noqa: ANN001, ANN202
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: ANN401
            return

        def do_GET(self) -> None:  # noqa: N802
            _send_json(self, 200, {"object": "list", "data": [{"id": BIG, "object": "model"}]})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                body = {}
            requests.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            })
            respond(self, body, requests)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return server, thread, base, requests


class DirectTransportTests(ReliabilityBase, unittest.IsolatedAsyncioTestCase):
    """Stateless direct HTTP bridge: remote payload in, upstream payload out."""

    async def asyncSetUp(self) -> None:
        ReliabilityBase.setUp(self)

    async def asyncTearDown(self) -> None:
        ReliabilityBase.tearDown(self)

    def _mock(self, respond):  # noqa: ANN001, ANN202
        server, thread, base, requests = _start_mock(respond)
        self.addCleanup(self._stop, server, thread)
        return base, requests

    @staticmethod
    def _stop(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    def _engine(self, base: str):
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], timeout_s=10,
            persist_state=False, models_url=base + "/v1/models",
            # Unit tests must never reach the built-in keyless per-IP
            # providers; the tier has dedicated tests in test_ip_fallback.
            include_ip_fallbacks=False,
        )
        return cfg, IiiEngine(self._catalog(cfg), config_loader=lambda: cfg)

    async def test_direct_json_forwards_caller_payload_without_local_context(self) -> None:
        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            _send_json(handler, 200, {
                "id": "up-1", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "DIRECT OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            })

        base, requests = self._mock(respond)
        cfg, engine = self._engine(base)
        messages = [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": [{"type": "text", "text": "remote context only"}]},
            {"role": "assistant", "content": "prior answer"},
            {"role": "user", "content": "repeat"},
        ]
        tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
        out = await engine.complete("@grt/iii/" + BIG, {
            "messages": messages, "temperature": 0.2, "max_tokens": 64,
            "tools": tools, "tool_choice": "auto", "stream_options": {"include_usage": True},
        })
        assert out.data is not None
        self.assertEqual(out.data["model"], "@grt/iii/" + BIG)
        self.assertEqual(out.data["choices"][0]["message"]["content"], "DIRECT OK")
        self.assertEqual(len(requests), 1)
        sent = requests[0]
        self.assertEqual(sent["path"], "/v1/chat/completions")
        self.assertEqual(sent["body"]["model"], BIG)
        self.assertEqual(sent["body"]["messages"], messages)
        self.assertEqual(sent["body"]["tools"], tools)
        self.assertEqual(sent["body"]["tool_choice"], "auto")
        self.assertEqual(sent["body"]["temperature"], 0.2)
        self.assertEqual(sent["body"]["max_tokens"], 64)
        self.assertFalse(sent["body"]["stream"])
        self.assertNotIn("stream_options", sent["body"])
        blob = json.dumps(sent["body"])
        for local_marker in ("Code Mode", "Working directory", "opencode-cli", ":\\opencode", "/opencode"):
            self.assertNotIn(local_marker, blob)
        self.assertEqual(sent["headers"].get("authorization"), "Bearer public")
        self.assertIn("opencode/", sent["headers"].get("user-agent", ""))
        self.assertEqual(sent["headers"].get("x-opencode-client"), "cli")
        self.assertEqual(engine.stats["ok"], 1)
        health = await engine.health()
        self.assertEqual(health["transport"], "direct")
        self.assertTrue(health["enabled"])

        # Gateway lane forwards the same stateless payload shape.
        cfg_gw = Config(farming_enabled=False)
        gw = Gateway(cfg_gw, IiiRuntime(catalog=engine.catalog, engine=engine))
        result = await gw.execute(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "gateway"}], "temperature": 0.3},
            stream=False,
        )
        self.assertEqual(result.data["choices"][0]["message"]["content"], "DIRECT OK")
        self.assertEqual(requests[-1]["body"]["messages"], [{"role": "user", "content": "gateway"}])
        self.assertEqual(requests[-1]["body"]["temperature"], 0.3)

    async def test_direct_stream_passthrough_and_model_rewrite(self) -> None:
        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            model = body.get("model") or BIG
            base_chunk = {"id": "cmpl-up", "object": "chat.completion.chunk", "created": 1, "model": model}
            _send_sse(handler, [
                {**base_chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello"}, "finish_reason": None}]},
                {**base_chunk, "choices": [{"index": 0, "delta": {"content": " world"}, "finish_reason": None}]},
                {**base_chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {**base_chunk, "choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}},
                b"data: [DONE]\n\n",
            ])

        base, requests = self._mock(respond)
        cfg, engine = self._engine(base)
        completion = await engine.complete(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "say hello"}], "temperature": 0.1},
            stream=True,
        )
        self.assertTrue(completion.stream)
        chunks = [chunk async for chunk in completion.chunks]  # type: ignore[union-attr]
        text = b"".join(chunks).decode("utf-8")
        self.assertIn('"content":"Hello"', text)
        self.assertIn('"content":" world"', text)
        self.assertIn('"model":"@grt/iii/' + BIG + '"', text)
        self.assertNotIn('"model":"' + BIG + '"', text)
        self.assertIn('"prompt_tokens":4', text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))
        sent = requests[0]
        self.assertTrue(sent["body"]["stream"])
        self.assertEqual(sent["body"]["stream_options"], {"include_usage": True})
        self.assertEqual(sent["body"]["messages"], [{"role": "user", "content": "say hello"}])
        self.assertEqual(engine.stats["ok"], 1)
        self.assertEqual(engine.stats["active"], 0)

    async def test_direct_429_uses_retry_after_header_and_cools_route(self) -> None:
        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            _send_json(
                handler, 429,
                {"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached."}},
                {"Retry-After": "90"},
            )

        base, requests = self._mock(respond)
        cfg, engine = self._engine(base)
        with self.assertRaises(IiiError) as first:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        self.assertTrue(first.exception.limit)
        self.assertGreaterEqual(float(first.exception.retry_after_s or 0), 88.0)
        self.assertLessEqual(float(first.exception.retry_after_s or 0), 91.0)
        status, code, _kind, _message, ra = classify_iii_error(first.exception)
        self.assertEqual((status, code), (429, "rate_limit_exceeded"))
        self.assertGreaterEqual(float(ra or 0), 88.0)
        self.assertEqual(len(requests), 1)

        # The route is cooling down: the next call fails fast without hitting upstream.
        with self.assertRaises(IiiError) as second:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(len(requests), 1)
        self.assertTrue(second.exception.limit)
        self.assertGreaterEqual(float(second.exception.retry_after_s or 0), 80.0)
        self.assertLessEqual(float(second.exception.retry_after_s or 0), 91.0)

        # A streaming request on a fresh engine also reports the limit before any chunk.
        base2, _requests2 = self._mock(lambda h, b, r: _send_json(
            h, 429,
            {"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached."}},
            {"Retry-After": "60"},
        ))
        _cfg2, engine2 = self._engine(base2)
        with self.assertRaises(IiiError) as streaming:
            await engine2.complete(
                "@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]}, stream=True,
            )
        self.assertTrue(streaming.exception.limit)
        self.assertGreaterEqual(float(streaming.exception.retry_after_s or 0), 58.0)

    async def test_direct_429_body_retry_after_ms_without_header(self) -> None:
        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            _send_json(handler, 429, {
                "type": "error",
                "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached.", "retryAfterMs": 45000},
            })

        base, _requests = self._mock(respond)
        _cfg, engine = self._engine(base)
        with self.assertRaises(IiiError) as ctx:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        self.assertTrue(ctx.exception.limit)
        self.assertGreaterEqual(float(ctx.exception.retry_after_s or 0), 43.0)
        self.assertLessEqual(float(ctx.exception.retry_after_s or 0), 46.0)

    async def test_direct_client_error_is_not_cooled_down(self) -> None:
        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            _send_json(handler, 400, {"error": {"message": "messages: invalid schema", "type": "invalid_request_error"}})

        base, requests = self._mock(respond)
        _cfg, engine = self._engine(base)
        with self.assertRaises(IiiError) as first:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        status, code, kind, _message, _ra = classify_iii_error(first.exception)
        self.assertEqual((status, code, kind), (400, "invalid_request", "invalid_request_error"))
        self.assertEqual(engine.cooldowns(), {})
        with self.assertRaises(IiiError):
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(len(requests), 2)
        self.assertEqual(engine.cooldowns(), {})

    async def test_direct_transport_enabled_without_cli_and_env_override(self) -> None:
        self.assertTrue(IiiConfig(transport="direct").effective_enabled)
        self.assertFalse(IiiConfig(transport="cli", cli=str(self.home / "missing.exe")).effective_enabled)
        self.assertEqual(IiiConfig().transport, "direct")
        self.assertEqual(IiiConfig().to_dict()["transport"], "direct")
        os.environ["III_TRANSPORT"] = "cli"
        self.assertEqual(IiiConfig.load().transport, "cli")
        os.environ["III_TRANSPORT"] = "direct"
        self.assertEqual(IiiConfig.load().transport, "direct")

    async def test_direct_relay_forwards_remote_payload_and_streams(self) -> None:
        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            if body.get("stream"):
                chunk = {
                    "id": "up-s", "object": "chat.completion.chunk", "created": 1,
                    "model": body.get("model"),
                    "choices": [{"index": 0, "delta": {"content": "relay-direct"}, "finish_reason": None}],
                }
                _send_sse(handler, [chunk, b"data: [DONE]\n\n"])
                return
            _send_json(handler, 200, {
                "id": "up-j", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "relay-json"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

        base, requests = self._mock(respond)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], timeout_s=10,
            persist_state=False, models_url=base + "/v1/models",
        )
        cfg.save()
        catalog = self._catalog(cfg)
        engine = IiiEngine(catalog, config_loader=lambda: cfg)
        relay = RelayServer(("127.0.0.1", 0), IiiRuntime(catalog=catalog, engine=engine))
        relay.start_loop()
        thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        relay_base = f"http://127.0.0.1:{relay.server_address[1]}"
        try:
            import urllib.request

            def call(payload: dict[str, Any]) -> tuple[int, bytes]:
                req = urllib.request.Request(
                    relay_base + "/v1/chat/completions",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, resp.read()

            status, body = await asyncio.to_thread(call, {
                "model": BIG, "messages": [{"role": "user", "content": "from remote box"}],
                "temperature": 0.4, "seed": 7, "response_format": {"type": "json_object"},
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "relay-json")
            sent = requests[-1]["body"]
            self.assertEqual(sent["messages"], [{"role": "user", "content": "from remote box"}])
            self.assertEqual(sent["temperature"], 0.4)
            self.assertEqual(sent["seed"], 7)
            self.assertEqual(sent["response_format"], {"type": "json_object"})
            self.assertFalse(sent["stream"])

            status, body = await asyncio.to_thread(call, {
                "model": BIG, "messages": [{"role": "user", "content": "stream it"}], "stream": True,
            })
            self.assertEqual(status, 200)
            text = body.decode("utf-8")
            self.assertIn("relay-direct", text)
            self.assertIn("[DONE]", text)
            self.assertTrue(requests[-1]["body"]["stream"])
            self.assertEqual(requests[-1]["body"]["stream_options"], {"include_usage": True})

            health_req = urllib.request.Request(relay_base + "/health")
            with urllib.request.urlopen(health_req, timeout=10) as resp:
                health = json.loads(resp.read())
            self.assertEqual(health["transport"], "direct")
            self.assertTrue(health["ok"])
            self.assertEqual(health["exit_pool"]["policy"], "rotate")
            self.assertIn("identity", health)
            self.assertIn("window_s", health["limit_retry"])
            self.assertEqual(health["double_layer_script"], "")
            self.assertIn("enabled", health["rotation"])
        finally:
            relay.shutdown()
            relay.server_close()
            thread.join(timeout=5)
            relay.stop_loop()

    async def test_relay_context_is_passthrough_not_local_prompts(self) -> None:
        # The machine is configured with local prompt modes; remote callers
        # through the relay must still get only their own messages.
        cfg = Config(
            farming_enabled=False, caveman="full", rtk=True, ponytail="full",
            workers_fallback_model="",
        )
        cfg.save()
        Catalog().seed()
        iii_cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], timeout_s=5,
            persist_state=False, models_url="http://127.0.0.1:1/v1/models",
            fallback_first=True, fallback_base_url="http://127.0.0.1:1/v1",
            fallback_model="@grt/qwen3.8-27b",
        )
        iii_cfg.save()
        catalog = self._catalog(iii_cfg)
        engine = IiiEngine(catalog, config_loader=lambda: iii_cfg)
        runtime = IiiRuntime(catalog=catalog, engine=engine)
        gw = Gateway(cfg, runtime)
        seen: list[dict[str, Any]] = []

        async def fake_upstream(payload, names, stream=False):
            seen.append(payload)
            return Completion(data={
                "id": "local", "object": "chat.completion", "model": names[0],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }, stream=False)

        gw.upstream.complete = fake_upstream  # type: ignore[method-assign]
        app = create_app(cfg, runtime)
        app[GATEWAY_KEY].upstream.complete = fake_upstream  # type: ignore[method-assign]
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            messages = [
                {"role": "system", "content": "remote system prompt"},
                {"role": "user", "content": "remote user question"},
            ]
            # Local gateway request gets the configured prompt modes.
            r = await client.post("/v1/chat/completions", json={
                "model": "@grt/qwen3.8-27b", "messages": messages,
            })
            self.assertEqual(r.status, 200)
            local_msgs = seen[-1]["messages"]
            self.assertEqual(local_msgs[0]["role"], "system")
            self.assertIn("remote system prompt", local_msgs[0]["content"])
            self.assertIn("telegraphically", local_msgs[0]["content"])
            self.assertIn("minimal, boring code", local_msgs[0]["content"])

            # Relay-forwarded request carries its own context only.
            r = await client.post("/v1/chat/completions", headers={
                "X-Gretong-Context": "passthrough",
            }, json={"model": "@grt/qwen3.8-27b", "messages": messages})
            self.assertEqual(r.status, 200)
            self.assertEqual(seen[-1]["messages"], messages)

            r = await client.post("/v1/messages", headers={
                "X-Gretong-Context": "passthrough",
            }, json={
                "model": "@grt/qwen3.8-27b", "max_tokens": 32,
                "system": "anthropic remote system",
                "messages": [{"role": "user", "content": "anthropic remote question"}],
            })
            self.assertEqual(r.status, 200)
            anth_msgs = seen[-1]["messages"]
            self.assertEqual(anth_msgs[0], {"role": "system", "content": "anthropic remote system"})
            self.assertEqual(anth_msgs[1], {"role": "user", "content": "anthropic remote question"})
            self.assertNotIn("telegraphically", json.dumps(anth_msgs))
        finally:
            await client.close()

    async def test_relay_fallback_forwards_passthrough_header(self) -> None:
        cfg = Config(farming_enabled=False, caveman="full", ponytail="full")
        cfg.save()
        received: list[dict[str, Any]] = []

        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            requests.append({"path": handler.path, "headers": {k.lower(): v for k, v in handler.headers.items()}, "body": body})
            _send_json(handler, 200, {
                "id": "fb", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "gateway-ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

        base, requests = self._mock(lambda h, b, r: respond(h, b, received))
        iii_cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], timeout_s=5,
            persist_state=False, models_url=base + "/v1/models",
            fallback_first=True, fallback_base_url=base + "/v1",
            fallback_model="@grt/qwen3.8-27b",
        )
        iii_cfg.save()
        catalog = self._catalog(iii_cfg)
        engine = IiiEngine(catalog, config_loader=lambda: iii_cfg)
        relay = RelayServer(("127.0.0.1", 0), IiiRuntime(catalog=catalog, engine=engine))
        relay.start_loop()
        thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        relay_base = f"http://127.0.0.1:{relay.server_address[1]}"
        try:
            import urllib.request

            messages = [
                {"role": "system", "content": "remote system"},
                {"role": "user", "content": "remote question"},
            ]
            req = urllib.request.Request(
                relay_base + "/v1/chat/completions",
                data=json.dumps({"model": BIG, "messages": messages}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            status, body = await asyncio.to_thread(
                lambda: (lambda resp: (resp.status, resp.read()))(urllib.request.urlopen(req, timeout=15))
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "gateway-ok")
            self.assertEqual(received[-1]["headers"].get("x-gretong-context"), "passthrough")
            self.assertEqual(received[-1]["body"]["messages"], messages)
            self.assertNotIn("telegraphically", json.dumps(received[-1]["body"]))
        finally:
            relay.shutdown()
            relay.server_close()
            thread.join(timeout=5)
            relay.stop_loop()

    async def test_relay_retries_fallback_after_direct_limit(self) -> None:
        # Workers-first mode: a transient 429 from the gateway fallback should
        # not turn into a client 429 when the direct lane is also limited.
        state = {"fallback_calls": 0}

        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            state["fallback_calls"] += 1
            if state["fallback_calls"] == 1:
                _send_json(handler, 429, {
                    "error": {"message": "pool busy", "type": "rate_limit_error", "code": "rate_limit_exceeded"},
                })
                return
            _send_json(handler, 200, {
                "id": "fb-retry", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "gateway-retry-ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

        base, requests = self._mock(respond)
        cfg = Config(farming_enabled=False)
        cfg.save()
        iii_cfg = IiiConfig(
            enabled=True, exits=[], timeout_s=5,
            persist_state=False, models_url=base + "/v1/models",
            fallback_first=True, fallback_base_url=base + "/v1",
            fallback_model="@grt/qwen3.8-27b",
        )
        iii_cfg.save()
        catalog = self._catalog(iii_cfg)
        engine = IiiEngine(
            catalog, config_loader=lambda: iii_cfg,
            attempt_fn=fake_attempt(lambda proxy, model: [("error", LIMIT_META)]),
        )
        relay = RelayServer(("127.0.0.1", 0), IiiRuntime(catalog=catalog, engine=engine))
        relay.start_loop()
        thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        relay_base = f"http://127.0.0.1:{relay.server_address[1]}"
        try:
            import urllib.request

            body = json.dumps({
                "model": BIG, "messages": [{"role": "user", "content": "retry fallback"}],
            }).encode("utf-8")
            req = urllib.request.Request(
                relay_base + "/v1/chat/completions", data=body,
                headers={"Content-Type": "application/json"},
            )
            status, raw = await asyncio.to_thread(
                lambda: (lambda resp: (resp.status, resp.read()))(urllib.request.urlopen(req, timeout=15))
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], "gateway-retry-ok")
            self.assertEqual(state["fallback_calls"], 2)
            self.assertEqual(engine.stats.get("requests", 0), 1)
            self.assertEqual(len(requests), 2)
        finally:
            relay.shutdown()
            relay.server_close()
            thread.join(timeout=5)
            relay.stop_loop()


def _recv_exact_sock(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise OSError("mock socket closed early")
        buf.extend(chunk)
    return bytes(buf)


def _relay_sockets(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class _Listener:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(32)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:  # pragma: no cover - overridden
        raise NotImplementedError


class MockSocks5Proxy(_Listener):
    """Minimal no-auth SOCKS5 CONNECT proxy for direct-transport tests."""

    def __init__(self) -> None:
        self.connects: list[tuple[str, int]] = []
        super().__init__()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(5.0)
            ver, nmethods = _recv_exact_sock(client, 2)
            methods = _recv_exact_sock(client, nmethods)
            if ver != 5 or 0 not in methods:
                client.sendall(b"\x05\xff")
                return
            client.sendall(b"\x05\x00")
            ver, cmd, _rsv, atyp = _recv_exact_sock(client, 4)
            if ver != 5 or cmd != 1:
                client.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            if atyp == 1:
                host = socket.inet_ntoa(_recv_exact_sock(client, 4))
            elif atyp == 3:
                length = _recv_exact_sock(client, 1)[0]
                host = _recv_exact_sock(client, length).decode("idna")
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact_sock(client, 16))
            else:
                client.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = int.from_bytes(_recv_exact_sock(client, 2), "big")
            self.connects.append((host, port))
            upstream = socket.create_connection((host, port), timeout=5.0)
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            threading.Thread(target=_relay_sockets, args=(upstream, client), daemon=True).start()
            _relay_sockets(client, upstream)
        except OSError:
            pass
        finally:
            for sock in (upstream, client):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass


class MockHttpProxy(_Listener):
    """Minimal HTTP proxy: CONNECT tunnelling and absolute-form stub responses."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.connects: list[tuple[str, int]] = []
        super().__init__()

    def _handle(self, client: socket.socket) -> None:
        try:
            client.settimeout(5.0)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(4096)
                if not chunk:
                    return
                head += chunk
            block, rest = head.split(b"\r\n\r\n", 1)
            lines = block.decode("latin1").split("\r\n")
            method, target, _version = lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for raw_line in lines[1:]:
                if ":" in raw_line:
                    key, value = raw_line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                host = host.strip("[]")
                self.connects.append((host, int(port)))
                upstream = socket.create_connection((host, int(port)), timeout=5.0)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                threading.Thread(target=_relay_sockets, args=(upstream, client), daemon=True).start()
                _relay_sockets(client, upstream)
                try:
                    upstream.close()
                except OSError:
                    pass
                return
            length = int(headers.get("content-length") or 0)
            while len(rest) < length:
                chunk = client.recv(4096)
                if not chunk:
                    break
                rest += chunk
            self.requests.append({
                "method": method,
                "target": target,
                "headers": headers,
                "body": rest[:length],
            })
            payload = json.dumps({
                "id": "proxy-up", "object": "chat.completion", "model": BIG,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "PROXY OK"},
                    "finish_reason": "stop",
                }],
            }).encode("utf-8")
            client.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + payload
            )
        except OSError:
            pass
        finally:
            try:
                client.close()
            except OSError:
                pass


class _PlainTLSContext:
    """Identity wrapper so proxy tunnels can be tested over loopback HTTP."""

    def wrap_socket(self, sock: socket.socket, server_hostname: str | None = None) -> socket.socket:
        del server_hostname
        return sock


class DirectProxyRotationTests(ReliabilityBase, unittest.IsolatedAsyncioTestCase):
    """Native SOCKS5/HTTP proxy support and WARP rotate-on-429 for direct."""

    async def asyncSetUp(self) -> None:
        ReliabilityBase.setUp(self)

    async def asyncTearDown(self) -> None:
        ReliabilityBase.tearDown(self)

    def _mock(self, respond):  # noqa: ANN001, ANN202
        server, thread, base, requests = _start_mock(respond)
        self.addCleanup(DirectTransportTests._stop, server, thread)
        return base, requests

    def _socks(self) -> MockSocks5Proxy:
        proxy = MockSocks5Proxy()
        self.addCleanup(proxy.close)
        return proxy

    def _http_proxy(self) -> MockHttpProxy:
        proxy = MockHttpProxy()
        self.addCleanup(proxy.close)
        return proxy

    def _plain_tls(self) -> None:
        import gretong.iii as iii_mod

        saved = iii_mod._SSL_CONTEXT
        iii_mod._SSL_CONTEXT = _PlainTLSContext()
        self.addCleanup(setattr, iii_mod, "_SSL_CONTEXT", saved)

    def _rotate_script(self, code: int = 0) -> tuple[Path, Path]:
        log = self.home / "rotate.log"
        script = self.home / "fake-rotate.py"
        script.write_text(
            "import os, sys\n"
            "with open(os.environ['FAKE_ROTATE_LOG'], 'a', encoding='utf-8') as fh:\n"
            "    fh.write(sys.argv[1] + '\\n')\n"
            "if os.environ.get('FAKE_ROTATE_FAIL_PORT') == sys.argv[1]:\n"
            "    sys.exit(1)\n"
            "sys.exit(int(os.environ.get('FAKE_ROTATE_EXIT', '0')))\n",
            encoding="utf-8",
        )
        os.environ["FAKE_ROTATE_LOG"] = str(log)
        os.environ["FAKE_ROTATE_EXIT"] = str(code)
        self.addCleanup(os.environ.pop, "FAKE_ROTATE_LOG", None)
        self.addCleanup(os.environ.pop, "FAKE_ROTATE_EXIT", None)
        self.addCleanup(os.environ.pop, "FAKE_ROTATE_FAIL_PORT", None)
        return script, log

    def _warp_conf(self, port: int, name: str = "proxy-1.conf", bind: str = "127.0.0.1") -> None:
        wdir = self.home / "warp"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / name).write_text(
            f"[socks5]\nBindAddress = {bind}:{port}\n", encoding="utf-8",
        )

    def _engine(self, cfg: IiiConfig) -> IiiEngine:
        # Never let unit tests reach the built-in keyless per-IP providers.
        cfg.include_ip_fallbacks = False
        return IiiEngine(self._catalog(cfg), config_loader=lambda: cfg)

    @staticmethod
    def _ok_chunk(handler: BaseHTTPRequestHandler, text: str) -> None:
        _send_json(handler, 200, {
            "id": "up-ok", "object": "chat.completion", "model": BIG,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        })

    @staticmethod
    def _limit(handler: BaseHTTPRequestHandler) -> None:
        _send_json(
            handler, 429,
            {"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached."}},
            {"Retry-After": "90"},
        )

    async def test_socks5_exit_forwards_json_and_stream_payloads(self) -> None:
        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            if not body.get("stream"):
                self._ok_chunk(handler, "SOCKS JSON OK")
                return
            base_chunk = {"id": "cmpl-socks", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
            _send_sse(handler, [
                {**base_chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "SOCKS"}, "finish_reason": None}]},
                {**base_chunk, "choices": [{"index": 0, "delta": {"content": " stream"}, "finish_reason": None}]},
                {**base_chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                b"data: [DONE]\n\n",
            ])

        base, requests = self._mock(respond)
        mock_port = int(base.rsplit(":", 1)[1])
        socks = self._socks()
        self._plain_tls()
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[f"socks5://127.0.0.1:{socks.port}"],
            include_warp=False, rotate_on_limit=False, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base.replace("http://", "https://") + "/v1/models",
        )
        engine = self._engine(cfg)
        messages = [
            {"role": "system", "content": "remote system"},
            {"role": "assistant", "content": "prior"},
            {"role": "user", "content": "latest"},
        ]
        out = await engine.complete("@grt/iii/" + BIG, {
            "messages": messages, "temperature": 0.25, "tools": [{"type": "function", "function": {"name": "f"}}],
        })
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "SOCKS JSON OK")
        self.assertEqual(requests[0]["path"], "/v1/chat/completions")
        self.assertEqual(requests[0]["body"]["messages"], messages)
        self.assertEqual(requests[0]["body"]["temperature"], 0.25)
        self.assertEqual(requests[0]["headers"].get("host"), f"127.0.0.1:{mock_port}")

        streamed = await engine.complete("@grt/iii/" + BIG, {
            "messages": messages, "stream_options": {"include_usage": True},
        }, stream=True)
        self.assertTrue(streamed.stream)
        text = b"".join([chunk async for chunk in streamed.chunks]).decode("utf-8")  # type: ignore[union-attr]
        self.assertIn('"content":"SOCKS"', text)
        self.assertIn('"content":" stream"', text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))
        self.assertEqual(requests[1]["body"]["messages"], messages)
        self.assertTrue(requests[1]["body"]["stream"])
        self.assertEqual(socks.connects, [("127.0.0.1", mock_port), ("127.0.0.1", mock_port)])
        self.assertEqual(engine.stats["ok"], 2)
        self.assertEqual(engine.stats["active"], 0)

    async def test_http_connect_proxy_tunnels_upstream_requests(self) -> None:
        base, requests = self._mock(
            lambda handler, body, reqs: self._ok_chunk(handler, "CONNECT OK")
        )
        mock_port = int(base.rsplit(":", 1)[1])
        proxy = self._http_proxy()
        self._plain_tls()
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[f"http://127.0.0.1:{proxy.port}"],
            include_warp=False, rotate_on_limit=False, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base.replace("http://", "https://") + "/v1/models",
        )
        engine = self._engine(cfg)
        out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "CONNECT OK")
        self.assertEqual(proxy.connects, [("127.0.0.1", mock_port)])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["path"], "/v1/chat/completions")
        self.assertEqual(requests[0]["body"]["messages"], [{"role": "user", "content": "hi"}])

    async def test_http_proxy_plain_http_uses_absolute_form_host_and_auth(self) -> None:
        proxy = self._http_proxy()
        cfg = IiiConfig(
            enabled=True, transport="direct",
            exits=[f"http://alice:s3cret@127.0.0.1:{proxy.port}"],
            include_warp=False, rotate_on_limit=False, direct_first=False,
            timeout_s=10, persist_state=False, models_url="http://upstream.invalid/v1/models",
        )
        engine = self._engine(cfg)
        out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "plain"}]})
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "PROXY OK")
        self.assertEqual(len(proxy.requests), 1)
        sent = proxy.requests[0]
        self.assertEqual(sent["method"], "POST")
        self.assertEqual(sent["target"], "http://upstream.invalid/v1/chat/completions")
        self.assertEqual(sent["headers"].get("host"), "upstream.invalid")
        expected_auth = "Basic " + base64.b64encode(b"alice:s3cret").decode("ascii")
        self.assertEqual(sent["headers"].get("proxy-authorization"), expected_auth)
        self.assertEqual(json.loads(sent["body"])["messages"], [{"role": "user", "content": "plain"}])

    async def test_429_on_auto_discovered_warp_slot_rotates_and_retries_json(self) -> None:
        state = {"calls": 0}

        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            state["calls"] += 1
            if state["calls"] == 1:
                self._limit(handler)
            else:
                self._ok_chunk(handler, "ROTATED OK")

        base, requests = self._mock(respond)
        socks = self._socks()
        self._warp_conf(socks.port)
        script, log = self._rotate_script(0)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=0.0,
            rotate_max_per_request=2, rotate_timeout_s=30.0, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        route = f"socks5://127.0.0.1:{socks.port}"
        self.assertEqual(warp_exit_urls(), [route])
        self.assertEqual(effective_exits(cfg), [route])
        engine = self._engine(cfg)
        out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "rotate"}]})
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "ROTATED OK")
        self.assertEqual(len(requests), 2)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), [str(socks.port)])
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertEqual(engine.stats["rotation_failures"], 0)
        self.assertEqual(engine.stats["attempts"], 2)
        self.assertEqual(engine.stats["ok"], 1)
        self.assertNotIn(route, engine.cooldowns())
        self.assertNotIn("direct", engine.cooldowns())
        health = await engine.health()
        self.assertTrue(health["rotation"]["enabled"])
        self.assertEqual(health["rotation"]["script"], str(script))
        self.assertEqual(health["rotation"]["max_per_request"], 2)

    async def test_429_on_rotated_route_retries_streaming_request(self) -> None:
        state = {"calls": 0}

        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            state["calls"] += 1
            if state["calls"] == 1:
                self._limit(handler)
                return
            chunk = {"id": "cmpl-r", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
            _send_sse(handler, [
                {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ROTATED STREAM"}, "finish_reason": None}]},
                {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                b"data: [DONE]\n\n",
            ])

        base, requests = self._mock(respond)
        socks = self._socks()
        self._warp_conf(socks.port)
        script, log = self._rotate_script(0)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=0.0,
            rotate_max_per_request=2, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        engine = self._engine(cfg)
        completion = await engine.complete(
            "@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "stream rotate"}]}, stream=True,
        )
        self.assertTrue(completion.stream)
        text = b"".join([chunk async for chunk in completion.chunks]).decode("utf-8")  # type: ignore[union-attr]
        self.assertIn("ROTATED STREAM", text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))
        self.assertEqual(len(requests), 2)
        self.assertTrue(requests[0]["body"]["stream"])
        self.assertTrue(requests[1]["body"]["stream"])
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), [str(socks.port)])
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertEqual(engine.stats["attempts"], 2)
        self.assertEqual(engine.stats["active"], 0)

    def _moving_rotate_script(self, new_port: int) -> Path:
        """Fake WARP script that rewrites proxy-1.conf to a new local port."""
        import gretong.iii as iii_mod

        script = self.home / "move-rotate.py"
        script.write_text(
            "import os, pathlib, sys\n"
            "conf = pathlib.Path(os.environ['FAKE_ROTATE_CONF'])\n"
            "text = conf.read_text(encoding='utf-8')\n"
            "conf.write_text(text.replace(sys.argv[1], os.environ['FAKE_ROTATE_NEW_PORT']), encoding='utf-8')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        os.environ["FAKE_ROTATE_CONF"] = str(self.home / "warp" / "proxy-1.conf")
        os.environ["FAKE_ROTATE_NEW_PORT"] = str(new_port)
        self.addCleanup(os.environ.pop, "FAKE_ROTATE_CONF", None)
        self.addCleanup(os.environ.pop, "FAKE_ROTATE_NEW_PORT", None)
        original = iii_mod._is_warp_rotate_script
        iii_mod._is_warp_rotate_script = lambda _path: True  # type: ignore[assignment]
        self.addCleanup(setattr, iii_mod, "_is_warp_rotate_script", original)
        return script

    async def test_rotation_follows_warp_slot_moved_to_new_port(self) -> None:
        state = {"calls": 0}

        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            state["calls"] += 1
            if state["calls"] == 1:
                self._limit(handler)
            else:
                self._ok_chunk(handler, "MOVED OK")

        base, requests = self._mock(respond)
        old = self._socks()
        new = self._socks()
        self._warp_conf(old.port)
        script = self._moving_rotate_script(new.port)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=0.0,
            rotate_max_per_request=1, rotate_timeout_s=30.0, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        old_route = f"socks5://127.0.0.1:{old.port}"
        new_route = f"socks5://127.0.0.1:{new.port}"
        engine = self._engine(cfg)
        out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "move"}]})
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "MOVED OK")
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(old.connects), 1)
        self.assertGreaterEqual(len(new.connects), 1)
        self.assertEqual(warp_exit_urls(), [new_route])
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertEqual(engine.stats["rotation_failures"], 0)
        self.assertEqual(engine.stats["attempts"], 2)
        self.assertEqual(engine.stats["ok"], 1)
        self.assertNotIn(old_route, engine.cooldowns())
        self.assertNotIn(new_route, engine.cooldowns())

    async def test_dead_warp_slot_rotates_on_connect_failure(self) -> None:
        base, requests = self._mock(
            lambda handler, body, reqs: self._ok_chunk(handler, "RECOVERED DEAD TUNNEL")
        )
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
        probe.close()
        live = self._socks()
        self._warp_conf(dead_port)
        script = self._moving_rotate_script(live.port)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=0.0,
            rotate_max_per_request=1, rotate_timeout_s=30.0, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        dead_route = f"socks5://127.0.0.1:{dead_port}"
        engine = self._engine(cfg)
        completion = await engine._complete_direct_json(
            cfg, BIG, BIG, {"messages": [{"role": "user", "content": "dead tunnel"}]}, [dead_route],
        )
        assert completion.data is not None
        self.assertEqual(completion.data["choices"][0]["message"]["content"], "RECOVERED DEAD TUNNEL")
        self.assertEqual(len(requests), 1)
        self.assertGreaterEqual(len(live.connects), 1)
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertEqual(engine.stats["rotation_failures"], 0)
        self.assertEqual(engine.stats["attempts"], 2)
        self.assertEqual(engine.stats["ok"], 1)
        self.assertNotIn(dead_route, engine.cooldowns())

    async def test_rotation_failure_keeps_cooldowns_and_reports_aggregate_429(self) -> None:
        base, requests = self._mock(lambda handler, body, reqs: self._limit(handler))
        socks = self._socks()
        self._warp_conf(socks.port)
        script, log = self._rotate_script(1)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=0.0,
            rotate_max_per_request=2, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        route = f"socks5://127.0.0.1:{socks.port}"
        engine = self._engine(cfg)
        with self.assertRaises(IiiError) as ctx:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "fail"}]})
        self.assertTrue(ctx.exception.limit)
        status, code, _kind, _message, ra = classify_iii_error(ctx.exception)
        self.assertEqual((status, code), (429, "rate_limit_exceeded"))
        self.assertGreaterEqual(float(ra or 0), 80.0)
        self.assertEqual(len(requests), 2)  # rotated route was not retried, then direct
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), [str(socks.port)])
        self.assertEqual(engine.stats["rotations"], 0)
        self.assertEqual(engine.stats["rotation_failures"], 1)
        self.assertEqual(engine.stats["attempts"], 2)
        self.assertIn(route, engine.cooldowns())
        self.assertIn("direct", engine.cooldowns())

    async def test_rotation_cap_limits_retries_per_request(self) -> None:
        base, requests = self._mock(lambda handler, body, reqs: self._limit(handler))
        socks = self._socks()
        self._warp_conf(socks.port)
        script, log = self._rotate_script(0)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=0.0,
            rotate_max_per_request=1, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        engine = self._engine(cfg)
        with self.assertRaises(IiiError):
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "cap"}]})
        # proxy 429 -> rotate -> retry proxy 429 (cap exhausted, no second rotation) -> direct 429
        self.assertEqual(len(requests), 3)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), [str(socks.port)])
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertEqual(engine.stats["attempts"], 3)

    async def test_rotation_throttle_skips_script_within_min_interval(self) -> None:
        base, requests = self._mock(lambda handler, body, reqs: self._limit(handler))
        socks = self._socks()
        self._warp_conf(socks.port)
        script, log = self._rotate_script(0)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=60.0,
            rotate_max_per_request=2, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        engine = self._engine(cfg)
        with self.assertRaises(IiiError) as first:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "first"}]})
        self.assertTrue(first.exception.limit)
        self.assertEqual(len(requests), 3)
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)

        with self.assertRaises(IiiError) as second:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "second"}]})
        self.assertTrue(second.exception.limit)
        self.assertIn("cooling down", str(second.exception))
        self.assertGreater(float(second.exception.retry_after_s or 0), 0.0)
        self.assertEqual(len(requests), 3)  # no upstream attempt while parked/throttled
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(engine.stats["rotations"], 1)

    async def test_all_routes_cooling_recovers_by_rotating_warp_route(self) -> None:
        state = {"calls": 0}

        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], requests: list[Any]) -> None:
            state["calls"] += 1
            if state["calls"] <= 3:
                self._limit(handler)
            else:
                self._ok_chunk(handler, "RECOVERED")

        base, requests = self._mock(respond)
        socks = self._socks()
        self._warp_conf(socks.port)
        script, log = self._rotate_script(0)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=0.0,
            rotate_max_per_request=1, direct_first=False,
            timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        route = f"socks5://127.0.0.1:{socks.port}"
        engine = self._engine(cfg)
        with self.assertRaises(IiiError):
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "park all"}]})
        self.assertEqual(len(requests), 3)
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertIn(route, engine.cooldowns())
        self.assertIn("direct", engine.cooldowns())

        out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "recover"}]})
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "RECOVERED")
        self.assertEqual(len(requests), 4)
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 2)
        self.assertEqual(engine.stats["rotations"], 2)
        self.assertEqual(engine.stats["attempts"], 4)
        self.assertNotIn(route, engine.cooldowns())
        self.assertIn("direct", engine.cooldowns())

    async def test_all_cooling_failure_moves_to_next_warp_slot(self) -> None:
        socks1 = self._socks()
        socks2 = self._socks()
        self._warp_conf(socks1.port, name="proxy-1.conf")
        self._warp_conf(socks2.port, name="proxy-2.conf")
        script, log = self._rotate_script(0)
        os.environ["FAKE_ROTATE_FAIL_PORT"] = str(socks1.port)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script=str(script), rotate_min_interval_s=60.0,
            rotate_max_per_request=2, timeout_s=10, persist_state=False,
        )
        engine = self._engine(cfg)
        routes = [f"socks5://127.0.0.1:{socks1.port}", f"socks5://127.0.0.1:{socks2.port}"]
        until = time.time() + 600.0
        for key in ["direct", *routes]:
            engine._cooldowns[key] = until
            engine._cooldown_limit[key] = True
        # First all-cooling request tries the first WARP slot, which fails; the
        # global throttle prevents hammering the second slot in the same call.
        self.assertEqual(await engine._plan_for_request(cfg), [])
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), [str(socks1.port)])
        self.assertEqual(engine.stats["rotation_failures"], 1)
        self.assertEqual(engine.stats["rotations"], 0)
        # After the throttle window, the next attempt skips the slot that just
        # failed and rotates the other one.
        engine._last_rotate_at -= 61.0
        self.assertEqual(await engine._plan_for_request(cfg), [routes[1]])
        self.assertEqual(
            log.read_text(encoding="utf-8").splitlines(), [str(socks1.port), str(socks2.port)],
        )
        self.assertEqual(engine.stats["rotation_failures"], 1)
        self.assertEqual(engine.stats["rotations"], 1)
        self.assertNotIn(routes[1], engine._cooldowns)
        self.assertIn(routes[0], engine._cooldowns)
        self.assertIn("direct", engine._cooldowns)

    async def test_warp_rotate_script_only_targets_discovered_warp_slots(self) -> None:
        socks = self._socks()
        wdir = self.home / "warp"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "rotate.ps1").write_text("exit 0\n", encoding="utf-8")
        self._warp_conf(socks.port, name="proxy-1.conf", bind="127.0.0.1")
        self._warp_conf(41967, name="proxy-2.conf", bind="0.0.0.0")
        (wdir / "proxy-3.conf").write_text("[http]\nBindAddress = 0.0.0.0:9999\n", encoding="utf-8")
        self.assertEqual(warp_exit_urls(), [
            f"socks5://127.0.0.1:{socks.port}", "socks5://127.0.0.1:41967",
        ])
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=True,
            rotate_on_limit=True, rotate_script="", timeout_s=10, persist_state=False,
        )
        engine = IiiEngine(self._catalog(cfg), config_loader=lambda: cfg)
        target = engine._rotation_target(cfg, f"socks5://127.0.0.1:{socks.port}")
        assert target is not None
        self.assertEqual(target[1], socks.port)
        self.assertEqual(target[0], wdir / "rotate.ps1")
        # Default warp script must not be invoked for arbitrary or HTTP proxy ports.
        self.assertIsNone(engine._rotation_target(cfg, "socks5://127.0.0.1:55555"))
        self.assertIsNone(engine._rotation_target(cfg, "http://127.0.0.1:8123"))
        self.assertIsNone(engine._rotation_target(cfg, None))
        # CLI transport rejects SOCKS5 slots, so WARP routes must be filtered out.
        cfg_cli = IiiConfig(enabled=True, transport="cli", exits=[], include_warp=True)
        self.assertEqual(effective_exits(cfg_cli), [])
        cfg_no_warp = IiiConfig(enabled=True, transport="direct", exits=[], include_warp=False)
        self.assertEqual(effective_exits(cfg_no_warp), [])
        # Explicit exits are deduped against auto-discovered WARP slots.
        cfg_explicit = IiiConfig(
            enabled=True, transport="direct", exits=[f"socks5://127.0.0.1:{socks.port}"], include_warp=True,
        )
        self.assertEqual(effective_exits(cfg_explicit), [
            f"socks5://127.0.0.1:{socks.port}", "socks5://127.0.0.1:41967",
        ])
        cfg.rotate_on_limit = False
        self.assertIsNone(engine._rotation_target(cfg, f"socks5://127.0.0.1:{socks.port}"))


_FAKE_CURL = '''
import json, os, sys
args = sys.argv[1:]
body = sys.stdin.buffer.read()
try:
    payload = json.loads(body.decode("utf-8"))
except Exception:
    payload = {}
with open(os.environ["FAKE_CURL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": args, "body": payload}) + "\\n")
mode = os.environ.get("FAKE_CURL_MODE", "ok")
out = sys.stdout.buffer
if mode == "error":
    sys.stderr.write("curl: (7) Failed to connect to 127.0.0.1 port 9\\n")
    sys.exit(7)
if mode == "limit":
    data = json.dumps({"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached."}}).encode()
    out.write(b"HTTP/1.1 429 Too Many Requests\\r\\nRetry-After: 7\\r\\nContent-Type: application/json\\r\\nContent-Length: " + str(len(data)).encode() + b"\\r\\n\\r\\n" + data)
    sys.exit(0)
model = payload.get("model", "big-pickle")
if payload.get("stream"):
    out.write(b"HTTP/1.1 200 OK\\r\\nContent-Type: text/event-stream\\r\\n\\r\\n")
    chunk = {"id": "curl-s", "object": "chat.completion.chunk", "created": 1, "model": model, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "CURL STREAM"}, "finish_reason": None}]}
    out.write(("data: " + json.dumps(chunk) + "\\n\\n").encode())
    out.write(b"data: [DONE]\\n\\n")
    out.flush()
else:
    data = json.dumps({"id": "curl-j", "object": "chat.completion", "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": "CURL JSON"}, "finish_reason": "stop"}]}).encode()
    out.write(b"HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\n\\r\\n" + data)
'''


class EgressPoolUpgradeTests(ReliabilityBase, unittest.IsolatedAsyncioTestCase):
    """Vision-style egress pool: policy, failover, retry window, identity, curl."""

    async def asyncSetUp(self) -> None:
        ReliabilityBase.setUp(self)

    async def asyncTearDown(self) -> None:
        ReliabilityBase.tearDown(self)

    def _mock(self, respond):  # noqa: ANN001, ANN202
        server, thread, base, requests = _start_mock(respond)
        self.addCleanup(DirectTransportTests._stop, server, thread)
        return base, requests

    def _socks(self) -> MockSocks5Proxy:
        proxy = MockSocks5Proxy()
        self.addCleanup(proxy.close)
        return proxy

    def _plain_tls(self) -> None:
        import gretong.iii as iii_mod

        saved = iii_mod._SSL_CONTEXT
        iii_mod._SSL_CONTEXT = _PlainTLSContext()
        self.addCleanup(setattr, iii_mod, "_SSL_CONTEXT", saved)

    def _engine(self, cfg: IiiConfig) -> IiiEngine:
        # Never let unit tests reach the built-in keyless per-IP providers.
        cfg.include_ip_fallbacks = False
        return IiiEngine(self._catalog(cfg), config_loader=lambda: cfg)

    def _fake_curl(self) -> tuple[Path, Path]:
        script = self.home / "fake-curl.py"
        log = self.home / "fake-curl.log"
        script.write_text(_FAKE_CURL, encoding="utf-8")
        os.environ["FAKE_CURL_LOG"] = str(log)
        self.addCleanup(os.environ.pop, "FAKE_CURL_LOG", None)
        self.addCleanup(os.environ.pop, "FAKE_CURL_MODE", None)
        return script, log

    def test_exit_pool_policies_rotate_sticky_and_weighted_random(self) -> None:
        exits = ["http://a.test:1", "http://b.test:2", "http://c.test:3"]
        rotate_cfg = IiiConfig(
            enabled=True, transport="direct", exits=exits, include_warp=False,
            exit_policy="rotate", direct_first=False, persist_state=False,
        )
        engine = self._engine(rotate_cfg)
        self.assertEqual(engine.route_plan(rotate_cfg), [*exits, None])
        self.assertEqual(engine.route_plan(rotate_cfg), [exits[1], exits[2], exits[0], None])
        engine._cooldowns[exits[1]] = time.time() + 60.0
        self.assertEqual(engine.route_plan(rotate_cfg), [exits[2], exits[0], None])

        sticky_cfg = IiiConfig(
            enabled=True, transport="direct", exits=exits, include_warp=False,
            exit_policy="sticky", direct_first=False, persist_state=False,
        )
        sticky = self._engine(sticky_cfg)
        self.assertEqual(sticky.route_plan(sticky_cfg)[0], exits[0])
        sticky._mark_success(exits[1], sticky_cfg)
        self.assertEqual(sticky.route_plan(sticky_cfg)[0], exits[1])
        # Once the sticky exit cools, the next healthy exit takes over.
        sticky._mark_failure(sticky_cfg, exits[1], "limited", retry_after=60.0)
        self.assertEqual(sticky.route_plan(sticky_cfg), [exits[0], exits[2], None])
        sticky._mark_success(exits[2], sticky_cfg)
        self.assertEqual(sticky.route_plan(sticky_cfg)[0], exits[2])

        random_cfg = IiiConfig(
            enabled=True, transport="direct", exits=exits, include_warp=False,
            exit_policy="random", direct_first=False, persist_state=False,
            exit_weights={exits[0]: 0.01, exits[1]: 1000.0, exits[2]: 1.0},
        )
        rand_engine = self._engine(random_cfg)
        firsts = [rand_engine.route_plan(random_cfg)[0] for _ in range(30)]
        self.assertGreater(firsts.count(exits[1]), 25)
        rand_engine._mark_success(exits[1], random_cfg)
        self.assertNotEqual(rand_engine.route_plan(random_cfg)[0], exits[1])
        for key in exits:
            rand_engine._cooldowns[key] = time.time() + 60.0
        self.assertEqual(rand_engine.route_plan(random_cfg), [None])

    def test_direct_headers_strip_forwarding_and_rotate_identity(self) -> None:
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=False,
            persist_state=False, models_url="https://opencode.ai/inference/openai/v1/models",
        )
        h0 = _direct_headers(cfg, False, 0)
        h1 = _direct_headers(cfg, False, 1)
        self.assertEqual(h0["Authorization"], "Bearer public")
        self.assertEqual(h0["User-Agent"], "opencode/latest/2.2.7/cli")
        self.assertEqual(h0["x-opencode-client"], "cli")
        self.assertNotEqual(h0["Accept-Language"], h1["Accept-Language"])
        for header in ("X-Forwarded-For", "x-real-ip", "Forwarded", "Via"):
            self.assertNotIn(header.lower(), {key.lower() for key in h0})
        dirty = {
            "Authorization": "Bearer public", "Content-Type": "application/json",
            "X-Forwarded-For": "1.2.3.4", "Forwarded": "for=1.2.3.4", "Via": "1.1 edge",
            "X-Real-IP": "1.2.3.4", "Proxy-Authorization": "Basic secret", "X-Forwarded-Host": "evil",
        }
        self.assertEqual(
            _sanitize_upstream_headers(dirty),
            {"Authorization": "Bearer public", "Content-Type": "application/json"},
        )
        # curl-impersonate supplies its own browser headers; no CLI UA is forced.
        curl_headers = _direct_headers(cfg, False, 0, for_curl=True)
        self.assertNotIn("User-Agent", curl_headers)
        self.assertEqual(curl_headers.get("x-opencode-client"), "cli")
        cfg.rotate_headers = False
        self.assertNotIn("Accept-Language", _direct_headers(cfg, False, 0))

    async def test_direct_attempts_rotate_identity_and_never_forward_headers(self) -> None:
        base, requests = self._mock(
            lambda handler, body, reqs: DirectProxyRotationTests._ok_chunk(handler, "IDENTITY OK")
        )
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=False, direct_first=True,
            rotate_on_limit=False, timeout_s=10, persist_state=False, models_url=base + "/v1/models",
        )
        engine = self._engine(cfg)
        for text in ("one", "two"):
            out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": text}]})
            assert out.data is not None
            self.assertEqual(out.data["choices"][0]["message"]["content"], "IDENTITY OK")
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(requests[0]["headers"]["accept-language"], requests[1]["headers"]["accept-language"])
        for sent in requests:
            headers = sent["headers"]
            for prefix in ("x-forwarded", "x-real-ip", "forwarded", "proxy-authorization"):
                self.assertFalse(any(key.startswith(prefix) or key == prefix for key in headers), headers)

    async def test_failover_on_407_502_503_504_and_stream_503(self) -> None:
        for status in (407, 502, 503, 504):
            self.assertTrue(_is_failover_error(f"upstream [iii:status={status}]"))
        self.assertFalse(_is_failover_error("bad request [iii:status=400]"))
        for status in (407, 502, 503, 504):
            with self.subTest(status=status):
                state = {"calls": 0}

                def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], reqs: list[Any],
                            status: int = status, state: dict[str, int] = state) -> None:
                    state["calls"] += 1
                    if state["calls"] == 1:
                        _send_json(handler, status, {"error": {"message": f"busy {status}"}})
                    else:
                        DirectProxyRotationTests._ok_chunk(handler, f"OK {status}")

                base, requests = self._mock(respond)
                socks1 = self._socks()
                socks2 = self._socks()
                self._plain_tls()
                cfg = IiiConfig(
                    enabled=True, transport="direct",
                    exits=[f"socks5://127.0.0.1:{socks1.port}", f"socks5://127.0.0.1:{socks2.port}"],
                    include_warp=False, rotate_on_limit=False, direct_first=False,
                    # This test pins sequential failover order/counts; hedging
                    # has dedicated tests in test_hedge.py.
                    hedge_parallel_attempts=0,
                    timeout_s=10, persist_state=False,
                    models_url=base.replace("http://", "https://") + "/v1/models",
                )
                engine = self._engine(cfg)
                out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
                assert out.data is not None
                self.assertEqual(out.data["choices"][0]["message"]["content"], f"OK {status}")
                self.assertEqual(len(requests), 2)
                self.assertGreaterEqual(len(socks1.connects), 1)
                self.assertGreaterEqual(len(socks2.connects), 1)
                self.assertEqual(engine.stats["attempts"], 2)
                self.assertEqual(engine.stats["ok"], 1)

        # Pre-commit stream failures fail over once per exit too.
        stream_state = {"calls": 0}

        def stream_respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], reqs: list[Any]) -> None:
            stream_state["calls"] += 1
            if stream_state["calls"] == 1:
                _send_json(handler, 503, {"error": {"message": "edge down"}})
                return
            chunk = {"id": "cmpl-503", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
            _send_sse(handler, [
                {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "STREAM AFTER 503"}, "finish_reason": None}]},
                {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                b"data: [DONE]\n\n",
            ])

        base, requests = self._mock(stream_respond)
        socks1 = self._socks()
        socks2 = self._socks()
        self._plain_tls()
        cfg = IiiConfig(
            enabled=True, transport="direct",
            exits=[f"socks5://127.0.0.1:{socks1.port}", f"socks5://127.0.0.1:{socks2.port}"],
            include_warp=False, rotate_on_limit=False, direct_first=False,
            hedge_parallel_attempts=0,
            timeout_s=10, persist_state=False,
            models_url=base.replace("http://", "https://") + "/v1/models",
        )
        engine = self._engine(cfg)
        completion = await engine.complete(
            "@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "stream"}]}, stream=True,
        )
        text = b"".join([chunk async for chunk in completion.chunks]).decode("utf-8")  # type: ignore[union-attr]
        self.assertIn("STREAM AFTER 503", text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))
        self.assertEqual(len(requests), 2)
        self.assertEqual(engine.stats["attempts"], 2)
        self.assertEqual(engine.stats["active"], 0)

    async def test_short_limit_retry_window_recovers_when_cooldown_expires(self) -> None:
        state = {"calls": 0}

        def respond(handler: BaseHTTPRequestHandler, body: dict[str, Any], reqs: list[Any]) -> None:
            state["calls"] += 1
            if state["calls"] == 1:
                _send_json(
                    handler, 429,
                    {"type": "error", "error": {"type": "FreeUsageLimitError", "message": "limit"}},
                    {"Retry-After": "1"},
                )
            else:
                DirectProxyRotationTests._ok_chunk(handler, "AFTER SHORT WAIT")

        base, requests = self._mock(respond)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=False, direct_first=True,
            rotate_on_limit=False, timeout_s=10, persist_state=False, models_url=base + "/v1/models",
            limit_retry_window_s=1.6, limit_retry_interval_s=0.05,
        )
        engine = self._engine(cfg)
        started = time.monotonic()
        out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "wait"}]})
        elapsed = time.monotonic() - started
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "AFTER SHORT WAIT")
        self.assertEqual(len(requests), 2)
        self.assertGreaterEqual(elapsed, 0.85)
        self.assertGreaterEqual(engine.stats["limit_retries"], 1)
        self.assertEqual(engine.stats["ok"], 1)
        self.assertNotIn("direct", engine.cooldowns())

        # No wait when cooldowns cannot expire and no fresh exit is possible.
        base2, requests2 = self._mock(lambda handler, body, reqs: DirectProxyRotationTests._limit(handler))
        cfg_no_wait = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=False, direct_first=True,
            rotate_on_limit=False, timeout_s=10, persist_state=False, models_url=base2 + "/v1/models",
            limit_retry_window_s=0.3, limit_retry_interval_s=0.05,
        )
        engine2 = self._engine(cfg_no_wait)
        started = time.monotonic()
        with self.assertRaises(IiiError) as ctx:
            await engine2.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "nowait"}]})
        self.assertLess(time.monotonic() - started, 0.25)
        self.assertEqual(len(requests2), 1)
        self.assertEqual(engine2.stats["limit_retries"], 0)
        self.assertTrue(ctx.exception.limit)
        self.assertGreaterEqual(float(ctx.exception.retry_after_s or 0), 80.0)

    async def test_curl_impersonate_backend_json_stream_proxy_and_errors(self) -> None:
        script, log = self._fake_curl()
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=False, direct_first=True,
            rotate_on_limit=False, timeout_s=10, persist_state=False,
            models_url="https://opencode.ai/inference/openai/v1/models",
            curl_impersonate=str(script), curl_impersonate_targets=list(DEFAULT_IMPERSONATE_TARGETS),
            rotate_headers=True,
        )
        self.assertEqual(curl_impersonate_path(cfg), script)
        engine = self._engine(cfg)
        out = await engine.complete("@grt/iii/" + BIG, {
            "messages": [{"role": "user", "content": "curl json"}], "temperature": 0.0,
        })
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "CURL JSON")
        entry0 = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        args0 = entry0["args"]
        self.assertEqual(args0[args0.index("--impersonate") + 1], "firefox147")
        self.assertIn("--noproxy", args0)
        self.assertIn("*", args0)
        self.assertEqual(entry0["body"]["messages"], [{"role": "user", "content": "curl json"}])
        sent_headers = [args0[i + 1].lower() for i, arg in enumerate(args0) if arg == "-H" and i + 1 < len(args0)]
        self.assertTrue(any(item.startswith("authorization: bearer public") for item in sent_headers))
        self.assertFalse(any(
            item.startswith(("x-forwarded", "forwarded:", "via:", "x-real-ip:")) for item in sent_headers
        ))

        completion = await engine.complete(
            "@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "curl stream"}]}, stream=True,
        )
        text = b"".join([chunk async for chunk in completion.chunks]).decode("utf-8")  # type: ignore[union-attr]
        self.assertIn("CURL STREAM", text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))
        entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        args1 = entries[1]["args"]
        self.assertEqual(args1[args1.index("--impersonate") + 1], "chrome136")
        self.assertIn("-N", args1)
        self.assertEqual(entries[1]["body"]["stream"], True)

        socks_argv = _curl_argv(cfg, script, "socks5://user:p%40ss@127.0.0.1:1080", False, 0)
        self.assertIn("socks5h://user:p%40ss@127.0.0.1:1080", socks_argv)
        http_argv = _curl_argv(cfg, script, "http://127.0.0.1:8123", False, 0)
        self.assertIn("http://127.0.0.1:8123", http_argv)

        os.environ["FAKE_CURL_MODE"] = "error"
        data, error = await engine._direct_attempt_json(cfg, BIG, {"messages": [{"role": "user", "content": "x"}]}, None)
        self.assertIsNone(data)
        self.assertIn("curl-impersonate:", error)
        self.assertTrue(_is_rotation_transport_error(error))

        os.environ["FAKE_CURL_MODE"] = "limit"
        with self.assertRaises(IiiError) as ctx:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "limit"}]})
        self.assertTrue(ctx.exception.limit)
        self.assertGreaterEqual(float(ctx.exception.retry_after_s or 0), 6.0)
        self.assertIn("direct", engine.cooldowns())

    async def test_double_layer_script_supplies_chained_exits_when_pool_is_empty(self) -> None:
        base, requests = self._mock(
            lambda handler, body, reqs: DirectProxyRotationTests._ok_chunk(handler, "VIA CHAIN")
        )
        socks = self._socks()
        self._plain_tls()
        exit_file = self.home / "chain-exits.txt"
        marker = self.home / "chain-ran.txt"
        script = self.home / "fake-chain.py"
        script.write_text(
            "import os, pathlib\n"
            "pathlib.Path(os.environ['FAKE_CHAIN_EXIT_FILE']).write_text(\n"
            "    os.environ['FAKE_CHAIN_ROUTE'] + '\\n', encoding='utf-8')\n"
            "pathlib.Path(os.environ['FAKE_CHAIN_MARKER']).write_text('ran', encoding='utf-8')\n",
            encoding="utf-8",
        )
        os.environ["FAKE_CHAIN_EXIT_FILE"] = str(exit_file)
        os.environ["FAKE_CHAIN_ROUTE"] = f"socks5://127.0.0.1:{socks.port}"
        os.environ["FAKE_CHAIN_MARKER"] = str(marker)
        for key in ("FAKE_CHAIN_EXIT_FILE", "FAKE_CHAIN_ROUTE", "FAKE_CHAIN_MARKER"):
            self.addCleanup(os.environ.pop, key, None)
        cfg = IiiConfig(
            enabled=True, transport="direct", exits=[], include_warp=False, exit_file=str(exit_file),
            double_layer_script=str(script), rotate_on_limit=False, direct_first=False,
            timeout_s=10, persist_state=False,
            models_url=base.replace("http://", "https://") + "/v1/models",
        )
        engine = self._engine(cfg)
        out = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "chain"}]})
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "VIA CHAIN")
        self.assertEqual(marker.read_text(encoding="utf-8"), "ran")
        self.assertGreaterEqual(len(socks.connects), 1)
        self.assertEqual(len(requests), 1)
        # The next request reuses the chained exit; the helper is not rerun.
        marker.unlink()
        out2 = await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "again"}]})
        assert out2.data is not None
        self.assertFalse(marker.exists())
        self.assertEqual(engine.stats["ok"], 2)
        health = await engine.health()
        self.assertEqual(health["double_layer_script"], str(script))

    def test_curl_impersonate_auto_finds_bundled_binary_for_service_home(self) -> None:
        import sys
        from unittest import mock

        if not sys.platform.startswith("win"):
            self.skipTest("Windows bundled path layout")
        owner = self.home / "owner"
        service_home = owner / ".gretong"
        deps = owner / "AppData" / "Local" / "Programs" / "ai.opencode.desktop" / "deps" / "impersonate"
        deps.mkdir(parents=True)
        fake = deps / "curl-impersonate.exe"
        fake.write_bytes(b"")
        saved_home = os.environ.get("GRETONG_HOME")
        saved_local = os.environ.get("LOCALAPPDATA")
        try:
            os.environ["GRETONG_HOME"] = str(service_home)
            os.environ["LOCALAPPDATA"] = str(self.home / "no-local-app-data")
            with mock.patch("gretong.iii.shutil.which", return_value=None), \
                    mock.patch("gretong.iii.home_dir", return_value=service_home):
                cfg = IiiConfig(enabled=True, curl_impersonate="auto")
                self.assertEqual(curl_impersonate_path(cfg), fake)
        finally:
            if saved_home is None:
                os.environ.pop("GRETONG_HOME", None)
            else:
                os.environ["GRETONG_HOME"] = saved_home
            if saved_local is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = saved_local

    def test_new_pool_config_roundtrip_and_env_overrides(self) -> None:
        cfg = IiiConfig(
            exit_policy="random",
            exit_weights={"http://127.0.0.1:8123": 2.5, "socks5://127.0.0.1:1080": 0.5},
            rotate_headers=False,
            curl_impersonate="auto",
            curl_impersonate_target="chrome136",
            curl_impersonate_targets=["firefox147", "chrome136"],
            limit_retry_window_s=30.0,
            limit_retry_interval_s=5.0,
            double_layer_script="chain.ps1",
        )
        cfg.save()
        loaded = IiiConfig.load()
        self.assertEqual(loaded.exit_policy, "random")
        self.assertEqual(loaded.exit_weights, {"http://127.0.0.1:8123": 2.5, "socks5://127.0.0.1:1080": 0.5})
        self.assertFalse(loaded.rotate_headers)
        self.assertEqual(loaded.curl_impersonate, "auto")
        self.assertEqual(loaded.curl_impersonate_target, "chrome136")
        self.assertEqual(loaded.curl_impersonate_targets, ["firefox147", "chrome136"])
        self.assertEqual(loaded.limit_retry_window_s, 30.0)
        self.assertEqual(loaded.limit_retry_interval_s, 5.0)
        self.assertEqual(loaded.double_layer_script, "chain.ps1")

        os.environ["III_EXIT_POLICY"] = "sticky"
        os.environ["III_EXIT_WEIGHTS"] = "http://a.test:1=3;http://b.test:2=1"
        os.environ["III_ROTATE_HEADERS"] = "0"
        os.environ["III_CURL_IMPERSONATE"] = "off"
        os.environ["III_CURL_IMPERSONATE_TARGETS"] = "chrome136"
        os.environ["III_LIMIT_RETRY_WINDOW"] = "12.5"
        os.environ["III_LIMIT_RETRY_INTERVAL"] = "2.5"
        os.environ["III_DOUBLE_LAYER_SCRIPT"] = "chain.sh"
        overridden = IiiConfig.load()
        self.assertEqual(overridden.exit_policy, "sticky")
        self.assertEqual(overridden.exit_weights, {"http://a.test:1": 3.0, "http://b.test:2": 1.0})
        self.assertFalse(overridden.rotate_headers)
        self.assertEqual(overridden.curl_impersonate, "")
        self.assertEqual(overridden.curl_impersonate_targets, ["chrome136"])
        self.assertEqual(overridden.limit_retry_window_s, 12.5)
        self.assertEqual(overridden.limit_retry_interval_s, 2.5)
        self.assertEqual(overridden.double_layer_script, "chain.sh")


def load_tests(loader, tests, pattern):  # noqa: ANN001
    suite = unittest.TestSuite()
    for case in (
        RetryAfterParsingTests, EngineReliabilityTests, DirectTransportTests,
        DirectProxyRotationTests, EgressPoolUpgradeTests, RelayFallbackTests,
        GatewayFallbackTests,
    ):
        suite.addTests(loader.loadTestsFromTestCase(case))
    return suite
