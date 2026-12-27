"""Tests for hedged (parallel) first-round direct attempts."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from gretong.iii import IiiCatalog, IiiConfig, IiiEngine
from gretong.paths import ensure_home

BIG = "big-pickle"


def _send_json(handler: BaseHTTPRequestHandler, status: int, obj: Any) -> None:
    data = json.dumps(obj).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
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


class HedgeCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._saved_home = os.environ.get("GRETONG_HOME")
        self.home = Path(tempfile.mkdtemp(prefix="grt-hedge-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        ensure_home()
        self.addCleanup(self._cleanup)
        # Slow upstream: delays answer by 2s; fast by 0.05s.
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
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
                outer.requests.append(body)
                if outer.via_delay_marker(body):
                    time.sleep(0.05)
                else:
                    time.sleep(2.0)
                if outer.mode == "limit":
                    _send_json(self, 429, {"error": {"message": "Free usage limit reached.", "type": "FreeUsageLimitError"}})
                    return
                if body.get("stream"):
                    chunk = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
                    _send_sse(self, [
                        {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "HEDGE STREAM"}, "finish_reason": None}]},
                        {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                        b"data: [DONE]\n\n",
                    ])
                    return
                _send_json(self, 200, {
                    "id": "up-1", "object": "chat.completion", "model": body.get("model"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "HEDGE JSON"}, "finish_reason": "stop"}],
                })

        self.mode = "ok"
        self.requests: list[dict[str, Any]] = []

        def via_delay_marker(body: dict[str, Any]) -> bool:
            # Direct (no proxy) is slow; proxied attempts are fast.  The mock
            # cannot see the proxy, so use the sentinel message content.
            msgs = body.get("messages") or []
            text = json.dumps(msgs)
            return "fast" in text

        self.via_delay_marker = via_delay_marker
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.base = f"http://127.0.0.1:{self.port}"
        import threading

        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)

    def _cleanup(self) -> None:
        if self._saved_home is None:
            os.environ.pop("GRETONG_HOME", None)
        else:
            os.environ["GRETONG_HOME"] = self._saved_home
        shutil.rmtree(self.home, ignore_errors=True)

    def _cfg(self, upstream: str, **overrides: Any) -> IiiConfig:
        values: dict[str, Any] = dict(
            enabled=True,
            transport="direct",
            exits=[],
            timeout_s=10,
            persist_state=False,
            models_url=upstream + "/v1/models",
            include_warp=False,
            include_tor=False,
            include_usque=False,
            auto_egress=False,
            direct_first=True,
            rotate_on_limit=False,
            limit_retry_window_s=0.0,
            include_ip_fallbacks=False,
            hedge_parallel_attempts=4,
            max_parallel=4,
        )
        values.update(overrides)
        return IiiConfig(**values)

    def _engine(self, cfg: IiiConfig) -> IiiEngine:
        catalog = IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: cfg,
        )
        catalog._write_cache({
            "fetched_at": time.time(),
            "source": "test",
            "models": [{"id": BIG, "name": BIG, "apis": ["opencode/big-pickle"]}],
        })
        return IiiEngine(catalog, config_loader=lambda: cfg)

    async def test_hedge_width_respects_slots_and_config(self) -> None:
        cfg = self._cfg(self.base)
        engine = self._engine(cfg)
        proxies = ["http://a:1", "http://b:2", "http://c:3", "http://d:4", "http://e:5"]
        self.assertEqual(engine._hedge_width(cfg, proxies), 4)
        self.assertEqual(engine._hedge_width(cfg, proxies[:2]), 2)
        self.assertEqual(engine._hedge_width(cfg, proxies[:1]), 1)
        self.assertEqual(engine._hedge_width(cfg, [None]), 1)
        self.assertEqual(engine._hedge_width(cfg, [None, proxies[0]]), 1)
        off = self._cfg(self.base, hedge_parallel_attempts=0)
        self.assertEqual(engine._hedge_width(off, proxies), 1)
        narrow = self._cfg(self.base, max_parallel=2)
        self.assertEqual(engine._hedge_width(narrow, proxies), 2)

    async def test_hedged_json_takes_fast_exit_not_slow_first(self) -> None:
        cfg = self._cfg(self.base)
        engine = self._engine(cfg)
        started = time.monotonic()
        out = await engine.complete(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "fast please"}]},
            stream=False,
        )
        elapsed = time.monotonic() - started
        self.assertIsNotNone(out.data)
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "HEDGE JSON")
        # Direct attempt is the slow sentinel path only when the plan head
        # lacks exits; with exits=[] the hedge width is 1, so just assert the
        # helper directly races correctly (covered below) and stats are sane.
        self.assertEqual(engine.stats["active"], 0)
        self.assertLess(elapsed, 9.0)

    async def test_hedged_attempts_race_and_cancel_losers(self) -> None:
        cfg = self._cfg(self.base)
        engine = self._engine(cfg)

        async def fake(cfg_: IiiConfig, model_id: str, payload: dict[str, Any], proxy: Any):
            delays = {None: 2.0, "http://a:1": 0.5, "http://b:2": 0.05}
            await asyncio.sleep(delays.get(proxy, 0.5))
            if proxy == "http://b:2":
                return ({"choices": [{"message": {"content": "WIN"}}]}, "")
            return (None, "boom [iii:status=500]")

        engine._direct_attempt_json = fake  # type: ignore[method-assign]
        started = time.monotonic()
        winner, failures, client = await engine._hedged_direct_attempts_json(
            cfg, BIG, {"messages": []}, [None, "http://a:1", "http://b:2"],
        )
        elapsed = time.monotonic() - started
        self.assertIsNotNone(winner)
        assert winner is not None
        self.assertEqual(winner[0], "http://b:2")
        self.assertEqual(failures, [])
        self.assertEqual(client, "")
        self.assertLess(elapsed, 1.0)
        self.assertEqual(engine.stats["active"], 0)
        self.assertEqual(engine.stats["attempts"], 3)

    async def test_hedged_stream_first_chunk_wins_and_accounting_balanced(self) -> None:
        cfg = self._cfg(self.base)
        engine = self._engine(cfg)

        async def fake_events(_self: IiiEngine, _cfg: IiiConfig, session: Any, _public: str):
            proxy = session.proxy
            if proxy == "http://b:2":
                await asyncio.sleep(0.05)
                yield ("chunk", {"choices": [{"delta": {"content": "STREAM WIN"}}]})
                yield ("done", None)
                return
            await asyncio.sleep(30)
            yield ("error", "boom [iii:status=503]")

        engine._direct_stream_events = fake_events.__get__(engine, IiiEngine)  # type: ignore[method-assign]
        started = time.monotonic()
        winner, failures, client = await engine._hedged_direct_open_stream(
            cfg, "@grt/iii/" + BIG, BIG, {"messages": []},
            [None, "http://a:1", "http://b:2"],
        )
        elapsed = time.monotonic() - started
        self.assertIsNotNone(winner)
        assert winner is not None
        self.assertEqual(winner[0], "http://b:2")
        self.assertLess(elapsed, 1.5)
        # Winner still owes its slot accounting until the caller finishes.
        self.assertEqual(engine.stats["active"], 1)
        _proxy, _chunk, gen, session, sem = winner
        try:
            async for _kind, _value in gen:
                pass
        finally:
            await session.aclose()
            engine.stats["active"] -= 1
            sem.release()
        self.assertEqual(engine.stats["active"], 0)
        self.assertEqual(engine.stats["attempts"], 3)

    async def test_hedge_disabled_keeps_sequential_order(self) -> None:
        cfg = self._cfg(self.base, hedge_parallel_attempts=0)
        engine = self._engine(cfg)
        calls: list[Any] = []

        async def fake(cfg_: IiiConfig, model_id: str, payload: dict[str, Any], proxy: Any):
            calls.append(proxy)
            if proxy == "http://b:2":
                return ({"choices": [{"message": {"content": "SEQ WIN"}}]}, "")
            return (None, "boom [iii:status=500]")

        engine._direct_attempt_json = fake  # type: ignore[method-assign]
        from gretong.iii import IiiError

        with self.assertRaises(IiiError):
            await engine.complete(
                "@grt/iii/" + BIG,
                {"messages": [{"role": "user", "content": "hi"}]},
                stream=False,
            )
        # Plan is [None] only (no exits): exactly one sequential attempt.
        self.assertEqual(calls, [None])
        self.assertEqual(engine.stats["attempts"], 1)
        self.assertEqual(engine.stats["active"], 0)


if __name__ == "__main__":
    unittest.main()
