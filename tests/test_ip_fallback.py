"""Tests for the per-IP quota last-resort fallback providers (engine level)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from gretong.iii import (
    IiiCatalog,
    IiiConfig,
    IiiEngine,
    IiiError,
    _direct_headers,
    ip_fallback_endpoint,
    ip_fallback_providers,
)
from gretong.paths import ensure_home

BIG = "big-pickle"
LIMIT_TEXT = (
    "Free usage limit reached [iii:status=429;"
    "retry_after_ms=4200000;kind=provider.free-limit]"
)


def _free_port_engine(cfg: IiiConfig) -> IiiEngine:
    catalog = IiiCatalog(
        cache_path=Path(cfg.__dict__.get("_home", ".")) / "store" / "iii-models.json",
        config_loader=lambda: cfg,
    )
    return IiiEngine(catalog, config_loader=lambda: cfg)


class _MockUpstream:
    """Minimal OpenAI-compatible mock recording requests and replying canned."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self._json(200, {"object": "list", "data": [{"id": BIG, "object": "model"}]})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw or b"{}")
                except Exception:
                    body = {}
                outer.requests.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                if outer.mode == "limit":
                    self._json(429, {"error": {"message": "Free usage limit reached", "type": "provider.free-limit"}})
                    return
                model = body.get("model") or "mock-model"
                self._json(200, {
                    "id": "mock-1", "object": "chat.completion", "model": model,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": "IP FALLBACK OK"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                })

            def _json(self, status: int, obj: Any) -> None:
                data = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.base = f"http://127.0.0.1:{self.port}"
        import threading

        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)


class IpFallbackCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._saved_home = os.environ.get("GRETONG_HOME")
        self.home = Path(tempfile.mkdtemp(prefix="grt-ipfb-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        ensure_home()
        self.primary = _MockUpstream("limit")
        self.provider = _MockUpstream("ok")
        self.addCleanup(self.primary.close)
        self.addCleanup(self.provider.close)
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        if self._saved_home is None:
            os.environ.pop("GRETONG_HOME", None)
        else:
            os.environ["GRETONG_HOME"] = self._saved_home
        shutil.rmtree(self.home, ignore_errors=True)

    def _cfg(self, **overrides: Any) -> IiiConfig:
        values: dict[str, Any] = dict(
            enabled=True,
            transport="direct",
            exits=[],
            timeout_s=10,
            persist_state=False,
            models_url=self.primary.base + "/v1/models",
            include_warp=False,
            include_tor=False,
            include_usque=False,
            auto_egress=False,
            direct_first=True,
            rotate_on_limit=False,
            limit_retry_window_s=0.0,
            include_ip_fallbacks=True,
            ip_fallback_providers=[f"mockip|{self.provider.base}/v1|mock-model"],
            ip_fallback_exits=[],
            ip_fallback_min_interval_s=0.0,
            ip_fallback_timeout_s=10.0,
        )
        values.update(overrides)
        cfg = IiiConfig(**values)
        cfg._home = str(self.home)  # type: ignore[attr-defined]
        return cfg

    def _engine(self, cfg: IiiConfig) -> IiiEngine:
        return _free_port_engine(cfg)

    async def test_config_parsing_env_and_headers(self) -> None:
        cfg = self._cfg()
        providers = ip_fallback_providers(cfg)
        self.assertEqual(len(providers), 1)
        self.assertEqual(providers[0]["label"], "mockip")
        self.assertEqual(providers[0]["model"], "mock-model")
        self.assertEqual(ip_fallback_providers(IiiConfig(ip_fallback_providers=["bad-entry"])), [])
        self.assertEqual(
            ip_fallback_endpoint(providers[0]["base_url"]),
            self.provider.base + "/v1/chat/completions",
        )
        # Env overrides: provider list, toggle, min interval.
        os.environ["III_IP_FALLBACK_PROVIDERS"] = f"envmock|{self.provider.base}/v1|env-model"
        os.environ["III_IP_FALLBACKS"] = "0"
        os.environ["III_IP_FALLBACK_MIN_INTERVAL"] = "7"
        try:
            loaded = IiiConfig.load()
            self.assertFalse(loaded.include_ip_fallbacks)
            self.assertEqual(loaded.ip_fallback_providers, [f"envmock|{self.provider.base}/v1|env-model"])
            self.assertEqual(loaded.ip_fallback_min_interval_s, 7.0)
        finally:
            for key in ("III_IP_FALLBACK_PROVIDERS", "III_IP_FALLBACKS", "III_IP_FALLBACK_MIN_INTERVAL"):
                os.environ.pop(key, None)
        # Header identity: opencode lane keeps Bearer public + marker; the
        # keyless per-IP lane sends neither.
        primary = _direct_headers(cfg, False, 0)
        self.assertEqual(primary.get("Authorization"), "Bearer public")
        self.assertEqual(primary.get("x-opencode-client"), "cli")
        keyless = _direct_headers(cfg, False, 0, token="", opencode_identity=False)
        self.assertNotIn("Authorization", keyless)
        self.assertNotIn("x-opencode-client", keyless)
        authed = _direct_headers(cfg, False, 0, token="sk-test", opencode_identity=False)
        self.assertEqual(authed.get("Authorization"), "Bearer sk-test")
        # Defaults ship the two verified keyless providers.
        defaults = ip_fallback_providers(IiiConfig())
        self.assertEqual([p["label"] for p in defaults], ["pollinations", "apisfreellm"])
        data = IiiConfig().to_dict()
        for key in ("include_ip_fallbacks", "ip_fallback_providers", "ip_fallback_exits",
                    "ip_fallback_min_interval_s", "ip_fallback_timeout_s"):
            self.assertIn(key, data)

    async def test_serves_when_primary_exhausted_all_exits(self) -> None:
        cfg = self._cfg()
        engine = self._engine(cfg)
        out = await engine.complete(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "hi"}], "temperature": 0.2},
            stream=False,
        )
        self.assertIsNotNone(out.data)
        assert out.data is not None
        self.assertEqual(out.data["choices"][0]["message"]["content"], "IP FALLBACK OK")
        self.assertEqual(out.data["model"], "@grt/iii/" + BIG)
        self.assertEqual(engine.stats["ip_fallback_ok"], 1)
        self.assertEqual(engine.stats["ok"], 1)
        self.assertEqual(len(self.provider.requests), 1)
        sent = self.provider.requests[0]
        self.assertEqual(sent["path"], "/v1/chat/completions")
        self.assertEqual(sent["body"]["model"], "mock-model")
        self.assertNotIn("authorization", sent["headers"])
        self.assertNotIn("x-opencode-client", sent["headers"])
        health = await engine.health()
        self.assertIn("ip_fallback", health)
        self.assertEqual(health["ip_fallback"]["providers"][0]["label"], "mockip")
        self.assertEqual(health["ip_fallback"]["ok"], 1)

    async def test_stream_is_emulated_from_buffered_answer(self) -> None:
        cfg = self._cfg()
        engine = self._engine(cfg)
        completion = await engine.complete(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "hi"}]},
            stream=True,
        )
        self.assertTrue(completion.stream)
        chunks = [chunk async for chunk in completion.chunks]  # type: ignore[union-attr]
        text = b"".join(chunks).decode("utf-8")
        self.assertIn('"content":"IP FALLBACK OK"', text)
        self.assertIn('"model":"@grt/iii/' + BIG + '"', text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))

    async def test_disabled_or_empty_providers_raise_cooling_error(self) -> None:
        for overrides in (
            {"include_ip_fallbacks": False},
            {"ip_fallback_providers": []},
        ):
            cfg = self._cfg(**overrides)
            engine = self._engine(cfg)
            with self.assertRaises(IiiError):
                await engine.complete(
                    "@grt/iii/" + BIG,
                    {"messages": [{"role": "user", "content": "hi"}]},
                    stream=False,
                )
            self.assertEqual(engine.stats["ip_fallback_ok"], 0)
        self.assertEqual(len(self.provider.requests), 0)

    async def test_provider_throttle_and_cooldown_skip(self) -> None:
        cfg = self._cfg(ip_fallback_min_interval_s=600.0)
        engine = self._engine(cfg)
        first = await engine.complete(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "one"}]},
            stream=False,
        )
        self.assertIsNotNone(first.data)
        # Second request inside the provider throttle window: primary still
        # limited, provider skipped -> cooling error, no extra upstream call.
        with self.assertRaises(IiiError):
            await engine.complete(
                "@grt/iii/" + BIG,
                {"messages": [{"role": "user", "content": "two"}]},
                stream=False,
            )
        self.assertEqual(len(self.provider.requests), 1)

    async def test_quota_breaker_skips_exhausted_primary(self) -> None:
        cfg = self._cfg(limit_retry_window_s=30.0, limit_retry_interval_s=5.0)
        engine = self._engine(cfg)
        first = await engine.complete(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "first"}]},
            stream=False,
        )
        self.assertIsNotNone(first.data)
        self.assertEqual(len(self.primary.requests), 1)
        self.assertEqual(engine.stats["quota_breaker_hits"], 1)
        self.assertTrue(engine._quota_breaker_open(cfg))
        status = engine.ip_fallback_status(cfg)
        self.assertTrue(status["quota_breaker"]["open"])
        self.assertGreater(status["quota_breaker"]["remaining_s"], 0.0)

        second = await engine.complete(
            "@grt/iii/" + BIG,
            {"messages": [{"role": "user", "content": "second"}]},
            stream=False,
        )
        self.assertIsNotNone(second.data)
        # Breaker open: the exhausted primary was not touched again.
        self.assertEqual(len(self.primary.requests), 1)
        self.assertEqual(len(self.provider.requests), 2)
        self.assertEqual(engine.stats["ip_fallback_ok"], 2)

        # Breaker disabled (no providers): the cooling error surfaces instead.
        cfg.include_ip_fallbacks = False
        self.assertFalse(engine._quota_breaker_open(cfg))

    async def test_quota_breaker_shared_across_processes(self) -> None:
        from pathlib import Path as _P

        def mk() -> tuple[IiiConfig, IiiEngine]:
            cfg = self._cfg(persist_state=True)
            catalog = IiiCatalog(
                cache_path=_P(self.home) / "store" / "iii-models.json",
                config_loader=lambda: cfg,
            )
            return cfg, IiiEngine(catalog, config_loader=lambda: cfg)

        cfg1, e1 = mk()
        cfg2, e2 = mk()
        err = (
            "Free usage limit reached [iii:status=429;"
            "retry_after_ms=3600000;kind=provider.free-limit]"
        )
        e1._mark_failure(cfg1, None, err, retry_after=3600.0)
        e1._trip_quota_breaker(cfg1, [err])
        self.assertTrue(e1._quota_breaker_open(cfg1))
        # Peer process adopts the persisted breaker without any local trip.
        self.assertTrue(e2._quota_breaker_open(cfg2))
        state_file = _P(self.home) / "store" / "iii-cooldowns.json"
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertIn("quota_breaker", saved)
        self.assertGreater(float(saved["quota_breaker"]["until"]), 0.0)
        # A (simulated) direct success in the peer clears the shared breaker.
        e2._mark_success(None, cfg2)
        e2._clear_quota_breaker()
        self.assertFalse(e2._quota_breaker_open(cfg2))
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertNotIn("quota_breaker", saved)
        # A fresh process after a restart adopts a newly tripped breaker.
        e1._mark_failure(cfg1, None, err, retry_after=3600.0)
        e1._trip_quota_breaker(cfg1, [err])
        _cfg3, e3 = mk()
        self.assertTrue(e3._quota_breaker_open(_cfg3))

    async def test_provider_failure_cools_down_that_exit_pair(self) -> None:
        self.provider.mode = "limit"
        cfg = self._cfg()
        engine = self._engine(cfg)
        with self.assertRaises(IiiError):
            await engine.complete(
                "@grt/iii/" + BIG,
                {"messages": [{"role": "user", "content": "hi"}]},
                stream=False,
            )
        status = engine.ip_fallback_status(cfg)
        routes = status["providers"][0]["cooling_routes"]
        self.assertEqual(list(routes.keys()), ["mockip@direct"])


if __name__ == "__main__":
    unittest.main()
