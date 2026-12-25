"""Tests for the native III engine, catalog, standalone relay and gateway wiring."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from gretong.catalog import Catalog
from gretong.config import Combo, Config
from gretong.iii import (
    IiiCatalog,
    IiiConfig,
    IiiEngine,
    IiiError,
    IiiRuntime,
    build_prompt,
    canonical_iii,
    is_iii_model,
    parse_cli_models,
    parse_free_models,
)
from gretong.paths import ensure_home
from gretong.relay import RelayServer, error_payload, prepare_payload, resolve_relay_model
from gretong.server import create_app

_III_ENV = (
    "III_CLI", "III_PROFILE", "III_WORK", "III_EXITS", "III_TIMEOUT",
    "III_MAX_PARALLEL", "III_MODELS_URL", "III_MODELS_TTL", "III_DIRECT_FIRST",
    "III_VERIFY_CLI_MODELS", "III_STRICT_MODELS", "III_DISABLED",
    "III_TRANSPORT", "III_DIRECT_USER_AGENT",
    "III_INCLUDE_WARP", "III_ROTATE_ON_LIMIT", "III_ROTATE_SCRIPT",
    "III_ROTATE_TIMEOUT", "III_ROTATE_MIN_INTERVAL", "III_ROTATE_MAX_PER_REQUEST",
)

FEED = {
    "data": [
        {
            "id": "big-pickle",
            "name": "Big Pickle",
            "type": "chat",
            "cost": {"text": {"input": "0", "output": "0"}},
            "api": {"chat-completions": {"supported": True}},
            "limit": {"context": 131072, "output": 8192},
            "capabilities": {"tools": {"supported": True}, "reasoning": {"supported": True}},
            "modalities": {"input": ["text", "image"]},
        },
        {
            "id": "muse-ember-1.1-free",
            "name": "Muse Ember 1.1 Free",
            "type": "chat",
            "cost": {"text": {"input": 0, "output": 0}},
            "api": {"responses": {"supported": True}},
        },
        {
            "id": "paid-model",
            "type": "chat",
            "cost": {"text": {"input": "1.5", "output": "0"}},
            "api": {"chat-completions": {}},
        },
        {
            "id": "embed-model",
            "type": "embedding",
            "cost": {"text": {"input": "0", "output": "0"}},
            "api": {"embeddings": {}},
        },
        {
            "id": "no-api-model",
            "type": "chat",
            "cost": {"text": {"input": "0", "output": "0"}},
            "api": {"images": {}},
        },
    ]
}

BIG = "big-pickle"
MUSE = "muse-ember-1.1-free"
CLI_LIST = [BIG, MUSE, "paid-model", "cli-only"]


def fake_attempt(script):
    """Build an attempt_fn from ``script(proxy, model_id) -> list[(kind, value)]``."""

    async def attempt(cfg, prompt, model_id, proxy, files=None):
        for kind, value in script(proxy, model_id):
            yield kind, value

    return attempt


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _III_ENV}
        for key in _III_ENV:
            os.environ.pop(key, None)
        self.home = Path(tempfile.mkdtemp(prefix="grt-iii-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        self._saved_home = os.environ.get("GRETONG_HOME")
        ensure_home()

    def tearDown(self) -> None:
        os.environ["GRETONG_HOME"] = self._saved_home or ""
        if self._saved_home is None:
            os.environ.pop("GRETONG_HOME", None)
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)


class ParseTests(unittest.TestCase):
    def test_canonical_names(self) -> None:
        self.assertEqual(canonical_iii(BIG), "@grt/iii/" + BIG)
        self.assertEqual(canonical_iii("opencode/" + BIG), "@grt/iii/" + BIG)
        self.assertEqual(canonical_iii("iii/" + BIG + "#tag"), "@grt/iii/" + BIG)
        self.assertTrue(is_iii_model("@grt/iii/big-pickle"))
        self.assertTrue(is_iii_model("@grt/iii"))
        self.assertFalse(is_iii_model("@grt/qwen3.8-27b"))

    def test_parse_free_models(self) -> None:
        models = parse_free_models(FEED)
        self.assertEqual([m.id for m in models], [BIG, MUSE])
        big = models[0]
        self.assertEqual(big.name, "Big Pickle")
        self.assertEqual(big.context, 131072)
        self.assertEqual(big.max_output, 8192)
        self.assertEqual(big.apis, ["chat-completions"])
        self.assertEqual(big.modalities, ["text", "image"])
        self.assertTrue(big.tools)
        self.assertTrue(big.reasoning)
        self.assertEqual(models[1].apis, ["responses"])

    def test_parse_cli_models(self) -> None:
        text = "opencode/big-pickle\nopencode/mimo-v2.6-flash-free\nopencode/big-pickle\nother/foo\n"
        self.assertEqual(parse_cli_models(text), [BIG, "mimo-v2.6-flash-free"])

    def test_build_prompt(self) -> None:
        prompt = build_prompt([
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "again"},
        ])
        self.assertIn("SYSTEM INSTRUCTIONS:\nbe terse", prompt)
        self.assertIn("USER:\nhi", prompt)
        self.assertIn("ASSISTANT:\nhello", prompt)


class ConfigTests(BaseCase):
    def test_roundtrip_and_env_overrides(self) -> None:
        cfg = IiiConfig.load()
        self.assertTrue(cfg.direct_first)
        self.assertFalse(cfg.verify_cli_models)
        self.assertEqual(cfg.max_parallel, 4)
        self.assertEqual(cfg.exits, ["http://127.0.0.1:8123", "http://127.0.0.1:8125"])
        self.assertTrue(cfg.include_warp)
        self.assertTrue(cfg.rotate_on_limit)
        self.assertEqual(cfg.rotate_script, "")
        self.assertEqual(cfg.rotate_max_per_request, 2)
        cfg.enabled = True
        cfg.exits = ["http://127.0.0.1:9001"]
        cfg.max_parallel = 7
        cfg.strict_models = True
        cfg.pinned_models = ["big-pickle"]
        cfg.include_warp = False
        cfg.rotate_on_limit = False
        cfg.rotate_script = "C:/tools/rotate.ps1"
        cfg.rotate_timeout_s = 45.0
        cfg.rotate_min_interval_s = 12.0
        cfg.rotate_max_per_request = 3
        cfg.save()
        again = IiiConfig.load()
        self.assertTrue(again.enabled)
        self.assertEqual(again.exits, ["http://127.0.0.1:9001"])
        self.assertEqual(again.max_parallel, 7)
        self.assertTrue(again.strict_models)
        self.assertEqual(again.pinned_models, ["big-pickle"])
        self.assertFalse(again.include_warp)
        self.assertFalse(again.rotate_on_limit)
        self.assertEqual(again.rotate_script, "C:/tools/rotate.ps1")
        self.assertEqual(again.rotate_timeout_s, 45.0)
        self.assertEqual(again.rotate_min_interval_s, 12.0)
        self.assertEqual(again.rotate_max_per_request, 3)
        self.assertEqual(again.to_dict()["rotate_max_per_request"], 3)

        os.environ["III_MAX_PARALLEL"] = "2"
        os.environ["III_EXITS"] = "http://127.0.0.1:7001,http://127.0.0.1:7002"
        os.environ["III_DISABLED"] = "1"
        os.environ["III_STRICT_MODELS"] = "0"
        os.environ["III_VERIFY_CLI_MODELS"] = "1"
        os.environ["III_INCLUDE_WARP"] = "1"
        os.environ["III_ROTATE_ON_LIMIT"] = "1"
        os.environ["III_ROTATE_SCRIPT"] = "C:/tools/env-rotate.ps1"
        os.environ["III_ROTATE_TIMEOUT"] = "30"
        os.environ["III_ROTATE_MIN_INTERVAL"] = "5"
        os.environ["III_ROTATE_MAX_PER_REQUEST"] = "4"
        loaded = IiiConfig.load()
        self.assertEqual(loaded.max_parallel, 2)
        self.assertEqual(loaded.exits, ["http://127.0.0.1:7001", "http://127.0.0.1:7002"])
        self.assertFalse(loaded.strict_models)
        self.assertTrue(loaded.verify_cli_models)
        self.assertFalse(loaded.effective_enabled)
        self.assertTrue(loaded.include_warp)
        self.assertTrue(loaded.rotate_on_limit)
        self.assertEqual(loaded.rotate_script, "C:/tools/env-rotate.ps1")
        self.assertEqual(loaded.rotate_timeout_s, 30.0)
        self.assertEqual(loaded.rotate_min_interval_s, 5.0)
        self.assertEqual(loaded.rotate_max_per_request, 4)


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="grt-iii-cat-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        self.cfg = IiiConfig(enabled=True, exits=[], verify_cli_models=True)

    async def asyncTearDown(self) -> None:
        shutil.rmtree(self.home, ignore_errors=True)

    def _catalog(self, fetched=None, listed=None, error=False) -> IiiCatalog:
        payload = FEED if fetched is None else fetched
        cli_ids = CLI_LIST if listed is None else listed

        async def fetcher(url):
            if error:
                raise IiiError("offline")
            return payload

        async def lister(cfg):
            return cli_ids

        return IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: self.cfg,
            fetcher=fetcher,
            cli_lister=lister,
        )

    async def test_refresh_intersects_feed_and_cli(self) -> None:
        catalog = self._catalog()
        self.assertTrue(await catalog.refresh(force=True))
        self.assertEqual(catalog.ids(), [BIG, MUSE])
        desc = catalog.describe()
        self.assertEqual(desc["count"], 2)
        self.assertEqual(desc["source"], IiiConfig().models_url)
        self.assertFalse(desc["stale"])
        self.assertTrue(desc["verify_cli_models"])
        self.assertEqual(desc["cli_models"], CLI_LIST)
        # A fresh cache survives a new instance without touching the network.
        fresh = IiiCatalog(cache_path=self.home / "store" / "iii-models.json", config_loader=lambda: self.cfg)
        fresh.load_cache()
        self.assertEqual(fresh.ids(), [BIG, MUSE])

    async def test_feed_is_authoritative_without_cli_verification(self) -> None:
        # Default config: the opencode /models feed defines the catalog, even
        # when the installed CLI reports fewer models for its profile.
        self.cfg = IiiConfig(enabled=True, exits=[])
        self.assertFalse(self.cfg.verify_cli_models)
        listed_calls: list[bool] = []

        async def lister(cfg):
            listed_calls.append(True)
            return [BIG]

        async def fetcher(url):
            return FEED

        catalog = IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: self.cfg,
            fetcher=fetcher,
            cli_lister=lister,
        )
        self.assertTrue(await catalog.refresh(force=True))
        self.assertEqual(catalog.ids(), [BIG, MUSE])
        self.assertEqual(listed_calls, [])
        desc = catalog.describe()
        self.assertEqual(desc["count"], 2)
        self.assertEqual(desc["candidates"], 2)
        self.assertFalse(desc["verify_cli_models"])
        self.assertEqual(desc["cli_models"], [])
        self.assertIsNone(desc["cli_checked_at"])

        # The cached catalog is now complete without any CLI probe.
        reloaded = IiiCatalog(cache_path=self.home / "store" / "iii-models.json", config_loader=lambda: self.cfg)
        self.assertEqual(reloaded.ids(), [BIG, MUSE])

    async def test_pinned_exclude_and_default(self) -> None:
        self.cfg.pinned_models = ["pinned-x"]
        self.cfg.exclude_models = [MUSE]
        catalog = self._catalog()
        await catalog.refresh(force=True)
        self.assertEqual(catalog.ids(), [BIG, "pinned-x"])
        self.assertEqual(catalog.default_id(), BIG)

        self.cfg.default_model = "pinned-x"
        self.assertEqual(catalog.default_id(), "pinned-x")

    async def test_aliases_and_fuzzy(self) -> None:
        catalog = self._catalog()
        await catalog.refresh(force=True)
        for name in ("@grt/iii/" + BIG, "iii/" + BIG, "opencode/" + BIG, "oc/" + BIG, BIG, BIG + "#free"):
            self.assertEqual(catalog.resolve_id(name), BIG)
        self.assertEqual(catalog.resolve_id("@grt/iii"), BIG)  # empty -> default
        self.assertIsNone(catalog.resolve_id("does-not-exist"))
        self.assertEqual(catalog.fuzzy_id("muse-ember-1.2-free"), MUSE)
        self.assertIsNone(catalog.fuzzy_id("totally-unrelated"))

    async def test_offline_uses_fallback_then_keeps_cache(self) -> None:
        offline = self._catalog(error=True)
        self.assertFalse(await offline.refresh(force=True))
        self.assertIn("offline", offline.last_refresh_error)
        self.assertGreaterEqual(len(offline.models()), 2)

        # Populate a cache, then fail a forced refresh: the old cache must stay.
        catalog = self._catalog()
        await catalog.refresh(force=True)
        catalog.fetcher = lambda url: self._raise(IiiError("offline"))
        self.assertFalse(await catalog.refresh(force=True))
        self.assertEqual(catalog.ids(), [BIG, MUSE])

    @staticmethod
    async def _raise(exc):
        raise exc


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="grt-iii-eng-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        self.cfg = IiiConfig(enabled=True, exits=[], verify_cli_models=False, timeout_s=30)
        self.catalog = IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: self.cfg,
        )
        self.catalog._write_cache({
            "fetched_at": time.time(),
            "source": "test",
            "models": [
                {"id": BIG, "name": "Big Pickle"},
                {"id": MUSE, "name": "Muse Ember"},
            ],
        })

    async def asyncTearDown(self) -> None:
        shutil.rmtree(self.home, ignore_errors=True)

    def _engine(self, attempt_fn, cfg=None) -> IiiEngine:
        cfg = cfg or self.cfg
        return IiiEngine(self.catalog, config_loader=lambda: cfg, attempt_fn=attempt_fn)

    async def test_json_failover_and_cooldown(self) -> None:
        cfg = IiiConfig(
            enabled=True,
            exits=["http://127.0.0.1:18123", "http://127.0.0.1:18125"],
            verify_cli_models=False,
            timeout_s=30,
        )
        calls: list[str | None] = []

        def script(proxy, model_id):
            calls.append(proxy)
            if proxy is None:
                return [("error", "free usage limit reached")]
            return [("text", "ok-" + proxy), ("usage", {"input": 3, "output": 2, "reason": "stop"})]

        engine = self._engine(fake_attempt(script), cfg)
        now = time.time()
        for exit_url in cfg.exits:
            engine._probe_cache[exit_url] = (now + 10, True)

        payload = {"messages": [{"role": "user", "content": "hi"}]}
        first = await engine.complete("@grt/iii/" + BIG, payload)
        self.assertEqual(first.model, "@grt/iii/" + BIG)
        self.assertEqual(first.data["choices"][0]["message"]["content"], "ok-http://127.0.0.1:18123")
        self.assertEqual(first.data["usage"]["total_tokens"], 5)
        self.assertEqual(calls, [None, "http://127.0.0.1:18123"])
        cooldowns = engine.cooldowns()
        self.assertIn("direct", cooldowns)
        self.assertGreaterEqual(cooldowns["direct"]["seconds_remaining"], 250)
        self.assertIn("usage limit", cooldowns["direct"]["reason"])

        # The direct route is cooling down and the exit cursor rotated.
        second = await engine.complete("@grt/iii/" + BIG, payload)
        self.assertEqual(second.data["choices"][0]["message"]["content"], "ok-http://127.0.0.1:18125")
        self.assertEqual(calls, [None, "http://127.0.0.1:18123", "http://127.0.0.1:18125"])
        self.assertEqual(engine.stats["requests"], 2)
        self.assertEqual(engine.stats["ok"], 2)
        self.assertEqual(engine.stats["attempts"], 3)

    async def test_json_all_routes_fail(self) -> None:
        engine = self._engine(fake_attempt(lambda proxy, model: [("error", "boom")]))
        with self.assertRaises(IiiError) as ctx:
            await engine.complete("@grt/iii/" + BIG, {"messages": [{"role": "user", "content": "hi"}]})
        self.assertIn("boom", str(ctx.exception))
        self.assertEqual(engine.stats["failed"], 1)
        self.assertIn("direct", engine.cooldowns())

    async def test_unknown_model_and_disabled(self) -> None:
        engine = self._engine(fake_attempt(lambda proxy, model: [("text", "ok")]))
        with self.assertRaises(IiiError):
            await engine.complete("@grt/iii/nope", {"messages": []})
        cfg = IiiConfig(enabled=False, exits=[], verify_cli_models=False)
        engine = self._engine(fake_attempt(lambda proxy, model: [("text", "ok")]), cfg)
        with self.assertRaises(IiiError) as ctx:
            await engine.complete("@grt/iii/" + BIG, {"messages": []})
        self.assertIn("disabled", str(ctx.exception))

    async def test_stream_failover_and_sse(self) -> None:
        cfg = IiiConfig(
            enabled=True,
            exits=["http://127.0.0.1:18123"],
            verify_cli_models=False,
            timeout_s=30,
        )
        calls: list[str | None] = []

        def script(proxy, model_id):
            calls.append(proxy)
            if proxy is None:
                return [("error", "rate limit exceeded")]
            return [
                ("text", "Hel"),
                ("text", "lo"),
                ("usage", {"input": 4, "output": 2, "reason": "stop"}),
            ]

        engine = self._engine(fake_attempt(script), cfg)
        engine._probe_cache["http://127.0.0.1:18123"] = (time.time() + 10, True)
        completion = await engine.complete("@grt/iii/" + BIG, {"messages": []}, stream=True)
        self.assertTrue(completion.stream)
        raw = b""
        assert completion.chunks is not None
        async for chunk in completion.chunks:
            raw += chunk
        text = raw.decode("utf-8")
        events = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        content = ""
        finish = None
        for event in events[:-1]:
            obj = json.loads(event)
            self.assertEqual(obj["object"], "chat.completion.chunk")
            self.assertEqual(obj["model"], "@grt/iii/" + BIG)
            for choice in obj["choices"]:
                content += (choice.get("delta") or {}).get("content") or ""
                finish = choice.get("finish_reason") or finish
        self.assertEqual(content, "Hello")
        self.assertEqual(finish, "stop")
        self.assertEqual(calls, [None, "http://127.0.0.1:18123"])
        self.assertEqual(engine.stats["ok"], 1)
        self.assertEqual(engine.stats["active"], 0)

    async def test_stream_first_attempt_only_error_raises(self) -> None:
        engine = self._engine(fake_attempt(lambda proxy, model: [("error", "usage limit reached")]))
        with self.assertRaises(IiiError):
            await engine.complete("@grt/iii/" + BIG, {"messages": []}, stream=True)
        self.assertEqual(engine.stats["active"], 0)

    async def test_test_helper(self) -> None:
        def script(proxy, model_id):
            if model_id == MUSE:
                return [("error", "model unavailable")]
            return [("text", "ok"), ("usage", {"input": 1, "output": 1, "reason": "stop"})]

        engine = self._engine(fake_attempt(script))
        result = await engine.test(BIG)
        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], "ok")
        bad = await engine.test("unknown-model")
        self.assertFalse(bad["ok"])
        self.assertIn("not in the III catalog", bad["error"])


def _http_json(url: str, payload: dict | None = None, timeout: float = 30.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, resp.headers.get("Content-Type", ""), body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read()


class RelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _III_ENV}
        for key in _III_ENV:
            os.environ.pop(key, None)
        self._saved_home = os.environ.get("GRETONG_HOME")
        self.home = Path(tempfile.mkdtemp(prefix="grt-iii-relay-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        ensure_home()
        self.cfg = IiiConfig(
            enabled=True,
            exits=[],
            verify_cli_models=False,
            timeout_s=30,
            cli=str(self.home / "missing-cli.exe"),
        )
        # Persist enabled=True so runtime.enabled() sees it too.
        self.cfg.save()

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

    def _catalog(self) -> IiiCatalog:
        catalog = IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: self.cfg,
        )
        catalog._write_cache({
            "fetched_at": time.time(),
            "source": "test",
            "models": [
                {"id": BIG, "name": "Big Pickle", "apis": ["chat-completions"], "context": 131072},
                {"id": MUSE, "name": "Muse Ember", "apis": ["responses"]},
            ],
        })
        return catalog

    def _start(self, script) -> tuple[RelayServer, threading.Thread, int]:
        catalog = self._catalog()
        engine = IiiEngine(catalog, config_loader=lambda: self.cfg, attempt_fn=fake_attempt(script))
        runtime = IiiRuntime(catalog=catalog, engine=engine)
        server = RelayServer(("127.0.0.1", 0), runtime)
        server.start_loop()
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        return server, thread, int(server.server_address[1])

    @staticmethod
    def _stop(server: RelayServer, thread: threading.Thread) -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        server.stop_loop()

    def test_models_health_json_stream_and_errors(self) -> None:
        def script(proxy, model_id):
            if model_id == MUSE:
                return [("error", "free usage limit reached")]
            return [
                ("text", "Hel"),
                ("text", "lo"),
                ("usage", {"input": 3, "output": 2, "reason": "stop"}),
            ]

        server, thread, port = self._start(script)
        base = f"http://127.0.0.1:{port}"
        try:
            status, _ctype, body = _http_json(base + "/v1/models")
            self.assertEqual(status, 200)
            models = json.loads(body)["data"]
            self.assertEqual([m["id"] for m in models], [BIG, MUSE])
            self.assertEqual(models[0]["owned_by"], "opencode")
            self.assertEqual(models[0]["context_length"], 131072)

            status, _ctype, body = _http_json(base + "/health")
            self.assertEqual(status, 200)
            health = json.loads(body)
            self.assertTrue(health["ok"])
            self.assertEqual(health["service"], "gretong-iii-relay")
            self.assertEqual(health["models"], 2)
            self.assertFalse(health["cli"])

            # Non-streaming JSON; the client may send any path ending in
            # chat/completions and either a bare id or an alias.
            status, _ctype, body = _http_json(base + "/v1/chat/completions", {
                "model": "opencode/" + BIG,
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertEqual(data["model"], BIG)
            self.assertEqual(data["choices"][0]["message"]["content"], "Hello")
            self.assertEqual(data["usage"]["total_tokens"], 5)

            # A stale model name falls back (fuzzy -> default) instead of 404.
            status, _ctype, body = _http_json(base + "/openai/v1/chat/completions", {
                "model": "deepseek-v4.1-flash-1214-free",
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["model"], BIG)

            # Streaming SSE.
            status, ctype, body = _http_json(base + "/v1/chat/completions", {
                "model": BIG,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            })
            self.assertEqual(status, 200)
            self.assertIn("text/event-stream", ctype)
            lines = body.decode("utf-8").splitlines()
            events = [line[6:] for line in lines if line.startswith("data: ")]
            self.assertEqual(events[-1], "[DONE]")
            content = ""
            for event in events[:-1]:
                obj = json.loads(event)
                for choice in obj["choices"]:
                    content += (choice.get("delta") or {}).get("content") or ""
            self.assertEqual(content, "Hello")

            # Upstream limit -> legacy 429 error contract.
            status, _ctype, body = _http_json(base + "/v1/chat/completions", {
                "model": MUSE,
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(status, 429)
            err = json.loads(body)["error"]
            self.assertEqual(err["type"], "rate_limit_error")
            self.assertEqual(err["code"], "rate_limit_exceeded")
            self.assertEqual(err["message"], "free usage limit reached or the upstream refused the request")

            status, _ctype, body = _http_json(base + "/v1/chat/completions", {"model": BIG, "messages": []})
            # The direct route was cooled down by the previous failure, so
            # the relay answers 429 (quota backpressure) without spawning CLI.
            self.assertEqual(status, 429)
            self.assertEqual(json.loads(body)["error"]["code"], "rate_limit_exceeded")

            status, _ctype, body = _http_json(base + "/v2/embeddings", {"model": BIG})
            self.assertEqual(status, 404)
        finally:
            self._stop(server, thread)

    def test_resolve_relay_model_and_error_payload(self) -> None:
        catalog = self._catalog()
        model_id, mapping = resolve_relay_model(catalog, self.cfg, "iii/" + BIG)
        self.assertEqual((model_id, mapping), (BIG, "exact"))
        model_id, mapping = resolve_relay_model(catalog, self.cfg, "")
        self.assertEqual((model_id, mapping), (BIG, "default"))
        model_id, mapping = resolve_relay_model(catalog, self.cfg, "big-pickle-2026")
        self.assertEqual((model_id, mapping), (BIG, "fuzzy"))
        model_id, mapping = resolve_relay_model(catalog, self.cfg, "totally-unknown")
        self.assertEqual((model_id, mapping), (BIG, "default"))

        self.cfg.strict_models = True
        model_id, mapping = resolve_relay_model(catalog, self.cfg, "totally-unknown")
        self.assertEqual((model_id, mapping), (None, "unknown"))

        status, payload = error_payload("free usage limit reached")
        self.assertEqual(status, 429)
        self.assertEqual(payload["error"]["code"], "rate_limit_exceeded")
        status, payload = error_payload("the III engine is disabled")
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"]["code"], "iii_disabled")
        status, payload = error_payload("everything exploded")
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"]["code"], "iii_unavailable")

    def test_prepare_payload_keeps_messages(self) -> None:
        cfg = Config.load()
        cfg.caveman = "off"
        cfg.rtk = False
        cfg.ponytail = "off"
        cfg.save()
        payload = prepare_payload({"messages": [{"role": "user", "content": "hello"}], "temperature": 1.0})
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hello"}])
        self.assertEqual(prepare_payload({"messages": []})["messages"], [{"role": "user", "content": ""}])

    def test_prepare_payload_does_not_inject_local_prompt_modes(self) -> None:
        cfg = Config.load()
        cfg.caveman = "full"
        cfg.rtk = True
        cfg.ponytail = "full"
        cfg.save()
        messages = [
            {"role": "system", "content": "remote system"},
            {"role": "user", "content": "remote question"},
        ]
        payload = prepare_payload({"messages": messages, "temperature": 0.2})
        self.assertEqual(payload["messages"], messages)
        self.assertEqual(payload["temperature"], 0.2)
        self.assertNotIn("telegraphically", json.dumps(payload))


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _III_ENV}
        for key in _III_ENV:
            os.environ.pop(key, None)
        self._saved_home = os.environ.get("GRETONG_HOME")
        self.home = Path(tempfile.mkdtemp(prefix="grt-iii-gw-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        ensure_home()
        fake_cli = self.home / "fake-cli.exe"
        fake_cli.write_text("x", encoding="utf-8")
        self.cfg = IiiConfig(
            enabled=True,
            cli=str(fake_cli),
            profile=str(self.home / "profile"),
            work=str(self.home / "work"),
            exits=[],
            verify_cli_models=False,
            timeout_s=30,
        )
        self.cfg.save()
        self.catalog = IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: self.cfg,
        )
        self.catalog._write_cache({
            "fetched_at": time.time(),
            "source": "test",
            "models": [{"id": BIG, "name": "Big Pickle"}, {"id": MUSE, "name": "Muse Ember"}],
        })

    async def asyncTearDown(self) -> None:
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

    async def _client(self, script, combos=None) -> TestClient:
        cfg = Config.load()
        cfg.farming_enabled = False
        if combos:
            cfg.combos = combos
        cfg.save()
        Catalog().seed()
        engine = IiiEngine(self.catalog, config_loader=lambda: self.cfg, attempt_fn=fake_attempt(script))
        runtime = IiiRuntime(catalog=self.catalog, engine=engine)
        app = create_app(cfg, runtime)
        client = TestClient(TestServer(app))
        await client.start_server()
        return client

    async def test_gateway_iii_models_and_chat(self) -> None:
        def script(proxy, model_id):
            return [("text", "Hel"), ("text", "lo"), ("usage", {"input": 3, "output": 2, "reason": "stop"})]

        client = await self._client(script, combos=[
            Combo(name="mix", models=["@grt/iii/" + BIG, "@grt/qwen3.8-27b"]),
        ])
        try:
            r = await client.get("/v1/models")
            self.assertEqual(r.status, 200)
            ids = [m["id"] for m in (await r.json())["data"]]
            self.assertIn("@grt/iii/" + BIG, ids)
            self.assertIn("@grt/iii/" + MUSE, ids)
            self.assertIn("@grt/mix", ids)

            r = await client.get("/health")
            health = await r.json()
            self.assertTrue(health["iii"]["enabled"])
            self.assertEqual(health["iii"]["models"], 2)

            r = await client.post("/v1/chat/completions", json={
                "model": "@grt/iii/" + BIG,
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(r.status, 200)
            data = await r.json()
            self.assertEqual(data["model"], "@grt/iii/" + BIG)
            self.assertEqual(data["choices"][0]["message"]["content"], "Hello")

            r = await client.post("/v1/chat/completions", json={
                "model": "@grt/iii/" + BIG,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            })
            self.assertEqual(r.status, 200)
            text = await r.text()
            events = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
            self.assertEqual(events[-1], "[DONE]")
            content = ""
            for event in events[:-1]:
                for choice in json.loads(event)["choices"]:
                    content += (choice.get("delta") or {}).get("content") or ""
            self.assertEqual(content, "Hello")

            # Unknown III model -> GRT_MODEL_GONE.
            r = await client.post("/v1/chat/completions", json={
                "model": "@grt/iii/removed-model",
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(r.status, 404)
            err = json.loads(await r.text())
            self.assertEqual(err["error"]["code"], "GRT_MODEL_GONE")

            # Anthropic Messages endpoint works through the III engine too.
            r = await client.post("/v1/messages", json={
                "model": "@grt/iii/" + MUSE,
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(r.status, 200)
            msg = await r.json()
            self.assertEqual(msg["type"], "message")
            self.assertEqual(msg["content"][0]["text"], "Hello")

            # A combo mixing III and Workers AI: rotation starts on the III
            # member first; then force the Workers AI member to fail first.
            r = await client.post("/v1/chat/completions", json={
                "model": "@grt/mix",
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["model"], "@grt/iii/" + BIG)
        finally:
            await client.close()

    async def test_gateway_combo_failover_from_workers_ai_to_iii(self) -> None:
        def script(proxy, model_id):
            return [("text", "from-iii")]

        client = await self._client(script, combos=[
            Combo(name="mix2", models=["@grt/qwen3.8-27b", "@grt/iii/" + BIG], rotate=False),
        ])
        try:
            # No farmed account -> Workers AI fails, III lane answers.
            r = await client.post("/v1/chat/completions", json={
                "model": "@grt/mix2",
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(r.status, 200)
            data = await r.json()
            self.assertEqual(data["model"], "@grt/iii/" + BIG)
            self.assertEqual(data["choices"][0]["message"]["content"], "from-iii")
        finally:
            await client.close()

    async def test_gateway_anthropic_tool_use_json_and_stream(self) -> None:
        def script(proxy, model_id):
            payload = {"tool_calls": [{"name": "get_weather", "arguments": {"city": "Jakarta"}}]}
            return [("text", json.dumps(payload))]

        client = await self._client(script)
        tools = [{
            "name": "get_weather",
            "description": "Look up weather",
            "input_schema": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        }]
        request = {
            "model": "@grt/iii/" + BIG,
            "max_tokens": 64,
            "tools": tools,
            "messages": [{"role": "user", "content": "What is the weather in Jakarta?"}],
        }
        try:
            r = await client.post("/v1/messages", json=request)
            self.assertEqual(r.status, 200)
            msg = await r.json()
            self.assertEqual(msg["stop_reason"], "tool_use")
            uses = [b for b in msg["content"] if b.get("type") == "tool_use"]
            self.assertEqual(len(uses), 1)
            self.assertEqual(uses[0]["name"], "get_weather")
            self.assertEqual(uses[0]["input"], {"city": "Jakarta"})

            r = await client.post("/v1/messages", json={**request, "stream": True})
            self.assertEqual(r.status, 200)
            events: list[tuple[str, dict]] = []
            for line in (await r.text()).splitlines():
                if line.startswith("event: "):
                    events.append((line[7:].strip(), {}))
                elif line.startswith("data: ") and events:
                    events[-1] = (events[-1][0], json.loads(line[6:]))
            names = [name for name, _ in events]
            self.assertIn("content_block_start", names)
            starts = [d for n, d in events if n == "content_block_start"]
            self.assertEqual(starts[0]["content_block"]["type"], "tool_use")
            self.assertEqual(starts[0]["content_block"]["name"], "get_weather")
            deltas = [d for n, d in events if n == "content_block_delta"]
            self.assertEqual(deltas[0]["delta"]["type"], "input_json_delta")
            self.assertEqual(json.loads(deltas[0]["delta"]["partial_json"]), {"city": "Jakarta"})
            message_deltas = [d for n, d in events if n == "message_delta"]
            self.assertEqual(message_deltas[-1]["delta"]["stop_reason"], "tool_use")
            self.assertEqual(names[-1], "message_stop")
        finally:
            await client.close()


def load_tests(loader, tests, pattern):  # noqa: ANN001
    suite = unittest.TestSuite()
    for case in (
        ParseTests, ConfigTests, CatalogTests, EngineTests, RelayTests, GatewayTests,
    ):
        suite.addTests(loader.loadTestsFromTestCase(case))
    return suite
