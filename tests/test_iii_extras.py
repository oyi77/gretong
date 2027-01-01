"""Tests for III tool calling, multimodal attachments, relay auth, monitoring
helpers and 9Router combo synchronisation."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from gretong import relay as relay_module
from gretong.iii import (
    IiiCatalog,
    IiiConfig,
    IiiEngine,
    IiiRuntime,
    build_command,
    build_prompt,
    completion_to_sse,
    extract_image_urls,
    finalize_tool_completion,
    normalize_tools,
    parse_tool_calls,
    prepare_attachments,
    run_cli_attempt,
    tool_choice_mode,
)
from gretong.paths import ensure_home
from gretong.relay import (
    RelayServer,
    current_combo_models,
    default_9router_db,
    fetch_relay_model_ids,
    prepare_payload,
    sync_nine_router_combo,
)

TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Look up weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    },
}]
PNG_1PX = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")

_ENV = (
    "III_CLI", "III_PROFILE", "III_WORK", "III_EXITS", "III_TIMEOUT",
    "III_MAX_PARALLEL", "III_MODELS_URL", "III_MODELS_TTL", "III_DIRECT_FIRST",
    "III_VERIFY_CLI_MODELS", "III_STRICT_MODELS", "III_DISABLED",
    "III_RELAY_TOKEN", "III_RELAY_MONITOR_S", "III_SYNC_NINE_ROUTER",
    "III_TRANSPORT", "III_DIRECT_USER_AGENT",
)


class PromptToolsTests(unittest.TestCase):
    def test_build_prompt_with_tools_messages_images_and_hints(self) -> None:
        messages = [
            {"role": "system", "content": "be helpful"},
            {"role": "user", "content": [{"type": "text", "text": "weather?"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Bandung\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "sunny"},
            {"role": "user", "content": "thanks"},
        ]
        prompt = build_prompt(messages, tools=TOOLS, tool_choice="required", options={"max_tokens": 120, "temperature": 0.1, "stop": ["END"]})
        self.assertIn("TOOLS AVAILABLE", prompt)
        self.assertIn("get_weather", prompt)
        self.assertIn("MUST call at least one", prompt)
        self.assertIn("[image #1]", prompt)
        self.assertIn("ASSISTANT tool_calls:", prompt)
        self.assertIn("Bandung", prompt)
        self.assertIn("TOOL_RESULT(c1):\nsunny", prompt)
        self.assertIn("under roughly 120 tokens", prompt)
        self.assertIn("deterministic", prompt)
        self.assertIn("END", prompt)

    def test_tool_choice_modes(self) -> None:
        specs = normalize_tools(TOOLS)
        self.assertEqual(specs[0]["name"], "get_weather")
        self.assertEqual(tool_choice_mode({"tool_choice": "none"}, specs), ("none", ""))
        self.assertEqual(tool_choice_mode({"tool_choice": "auto"}, specs), ("auto", ""))
        self.assertEqual(tool_choice_mode({"tool_choice": {"type": "function", "function": {"name": "get_weather"}}}, specs), ("forced", "get_weather"))
        self.assertEqual(tool_choice_mode({"tool_choice": {"type": "function", "function": {"name": "other"}}}, specs), ("auto", ""))
        prompt = build_prompt([{"role": "user", "content": "hi"}], tools=TOOLS, tool_choice="none")
        self.assertNotIn("TOOLS AVAILABLE", prompt)

    def test_parse_tool_calls_variants(self) -> None:
        calls = parse_tool_calls('{"tool_calls":[{"name":"get_weather","arguments":{"city":"Jakarta"}}]}', {"get_weather"})
        self.assertIsNotNone(calls)
        assert calls is not None
        self.assertEqual(calls[0]["type"], "function")
        self.assertEqual(calls[0]["function"]["name"], "get_weather")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"city": "Jakarta"})
        fenced = "```json\n{\"name\":\"get_weather\",\"arguments\":{\"city\":\"Bogor\"}}\n```"
        self.assertIsNotNone(parse_tool_calls(fenced, {"get_weather"}))
        self.assertIsNone(parse_tool_calls("plain answer", {"get_weather"}))
        self.assertIsNone(parse_tool_calls('{"tool_calls":[{"name":"unknown","arguments":{}}]}', {"get_weather"}))

    def test_finalize_tool_completion(self) -> None:
        data = {
            "id": "x", "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "{\"tool_calls\":[{\"name\":\"get_weather\",\"arguments\":{\"city\":\"Depok\"}}]}"}, "finish_reason": "stop"}],
        }
        specs = normalize_tools(TOOLS)
        finalize_tool_completion(data, specs, "auto")
        message = data["choices"][0]["message"]
        self.assertIsNone(message["content"])
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "get_weather")
        self.assertEqual(data["choices"][0]["finish_reason"], "tool_calls")
        # Forced choice with a different tool leaves the text untouched.
        other = {"choices": [{"message": {"role": "assistant", "content": "{\"tool_calls\":[{\"name\":\"get_weather\",\"arguments\":{}}]}"}, "finish_reason": "stop"}]}
        finalize_tool_completion(other, specs, "forced", "get_weather")
        self.assertIn("tool_calls", other["choices"][0]["message"])

    def test_completion_to_sse_tool_calls(self) -> None:
        data = {
            "id": "chatcmpl-x", "model": "@grt/iii/big-pickle", "created": 1,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Jakarta\"}"}},
            ]}, "finish_reason": "tool_calls"}],
        }

        async def collect() -> list[str]:
            return [chunk.decode("utf-8") async for chunk in completion_to_sse(data)]

        events = asyncio.run(collect())
        self.assertEqual(events[-1], "data: [DONE]\n\n")
        objects = [json.loads(e[6:]) for e in events[:-1]]
        deltas = [o["choices"][0]["delta"] for o in objects]
        self.assertEqual(deltas[1]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(deltas[1]["tool_calls"][0]["function"]["name"], "get_weather")
        self.assertEqual(objects[-1]["choices"][0]["finish_reason"], "tool_calls")


class AttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_and_cleanup(self) -> None:
        data_url = "data:image/png;base64," + PNG_1PX
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "color?"}, {"type": "image_url", "image_url": {"url": data_url}}]},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "ftp://unsupported/x.png"}}]},
        ]
        self.assertEqual(len(extract_image_urls(messages)), 2)
        prepared = await prepare_attachments(messages)
        self.assertEqual(len(prepared.paths), 1)
        self.assertTrue(Path(prepared.paths[0]).is_file())
        self.assertEqual(Path(prepared.paths[0]).suffix, ".png")
        self.assertEqual(len(prepared.notes), 1)
        temp_dir = prepared.temp_dir
        self.assertTrue(Path(temp_dir).is_dir())
        prepared.cleanup()
        self.assertFalse(Path(temp_dir).exists())
        prepared.cleanup()  # idempotent

    async def test_build_command_with_files(self) -> None:
        cfg = IiiConfig(cli="cli.exe")
        cmd = build_command(cfg, "big-pickle", ["C:/tmp/a.png"])
        self.assertEqual(cmd[-2:], ["--file", "C:/tmp/a.png"])
        self.assertIn("opencode/big-pickle", cmd)

    async def test_long_multimodal_prompt_fails_clearly(self) -> None:
        cfg = IiiConfig(cli="cli.exe")
        events = [
            event async for event in run_cli_attempt(
                cfg, "x" * 24001, "big-pickle", None, ["C:/tmp/a.png"]
            )
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "error")
        self.assertIn("exceeds 24000 characters", events[0][1])


class _EnvCase(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ENV}
        for key in _ENV:
            os.environ.pop(key, None)
        self._saved_home = os.environ.get("GRETONG_HOME")
        self.home = Path(tempfile.mkdtemp(prefix="grt-iii-x-"))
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


class ConfigExtrasTests(_EnvCase):
    def test_new_settings_roundtrip_and_env(self) -> None:
        cfg = IiiConfig.load()
        self.assertEqual(cfg.timeout_s, 300)
        self.assertEqual(cfg.monitor_interval_s, 300.0)
        self.assertEqual(cfg.relay_token, "")
        self.assertFalse(cfg.sync_nine_router)
        cfg.relay_token = "tok"
        cfg.monitor_interval_s = 120
        cfg.sync_nine_router = True
        cfg.nine_router_db = r"C:\tmp\data.sqlite"
        cfg.nine_router_combo = "iii"
        cfg.nine_router_prefix = "iii"
        cfg.save()
        loaded = IiiConfig.load()
        self.assertEqual(loaded.relay_token, "tok")
        self.assertEqual(loaded.monitor_interval_s, 120)
        self.assertTrue(loaded.sync_nine_router)
        self.assertEqual(loaded.nine_router_db, r"C:\tmp\data.sqlite")

        os.environ["III_RELAY_TOKEN"] = "envtok"
        os.environ["III_RELAY_MONITOR_S"] = "90"
        os.environ["III_SYNC_NINE_ROUTER"] = "0"
        os.environ["III_TIMEOUT"] = "150"
        os.environ["NINEROUTER_COMBO"] = "combo-x"
        loaded = IiiConfig.load()
        self.assertEqual(loaded.relay_token, "envtok")
        self.assertEqual(loaded.monitor_interval_s, 90)
        self.assertFalse(loaded.sync_nine_router)
        self.assertEqual(loaded.timeout_s, 150)
        self.assertEqual(loaded.nine_router_combo, "combo-x")


class LoggingTests(_EnvCase):
    def tearDown(self) -> None:
        logger = relay_module._FILE_LOGGER
        if logger is not None:
            # Only remove relay's file handler; pytest may have attached its
            # own LogCaptureHandler to this non-propagating logger.
            for handler in list(logger.handlers):
                if not isinstance(handler, logging.handlers.RotatingFileHandler):
                    continue
                try:
                    handler.flush()
                    handler.close()
                except Exception:
                    pass
                logger.removeHandler(handler)
        relay_module._FILE_LOGGER = None
        super().tearDown()

    def test_rotating_file_log_and_monitor_config(self) -> None:
        relay_module.setup_file_logging()
        relay_module.log("hello-relay-file-log")
        logger = relay_module._FILE_LOGGER
        self.assertIsNotNone(logger)
        assert logger is not None
        rotating = [
            h for h in logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        self.assertEqual(len(rotating), 1)
        self.assertEqual(rotating[0].maxBytes, 1_000_000)
        self.assertEqual(rotating[0].backupCount, 3)
        rotating[0].flush()
        path = self.home / "logs" / "relay.log"
        self.assertTrue(path.is_file())
        self.assertIn("hello-relay-file-log", path.read_text(encoding="utf-8"))
        # Calling setup again is idempotent (no duplicate file handlers).
        relay_module.setup_file_logging()
        rotating = [
            h for h in logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        self.assertEqual(len(rotating), 1)

    def test_rotating_handler_survives_locked_log_rename(self) -> None:
        # Two relay processes can share logs/relay.log; on Windows the rename
        # then raises PermissionError.  Logging must keep appending instead of
        # dumping a traceback to stderr on every record.
        relay_module.setup_file_logging()
        relay_module.log("before-lock-rename")
        logger = relay_module._FILE_LOGGER
        assert logger is not None
        handler = next(
            h for h in logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        )
        handler.flush()
        path = self.home / "logs" / "relay.log"
        self.assertGreater(path.stat().st_size, 0)
        original = os.rename

        def deny(src: str, dst: str) -> None:
            raise PermissionError(32, "file is in use", src, None, dst)

        os.rename = deny  # type: ignore[assignment]
        try:
            handler.doRollover()
            relay_module.log("after-lock-rename")
        finally:
            os.rename = original
            handler.flush()
        text = path.read_text(encoding="utf-8")
        self.assertIn("before-lock-rename", text)
        self.assertIn("after-lock-rename", text)


def _http(url: str, payload: dict | None = None, headers: dict[str, str] | None = None, timeout: float = 20.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class RelayExtrasTests(_EnvCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = IiiConfig(
            enabled=True, exits=[], verify_cli_models=False, timeout_s=30,
            cli=str(self.home / "missing-cli.exe"), relay_token="secret-token",
        )
        self.cfg.save()
        self.catalog = IiiCatalog(
            cache_path=self.home / "store" / "iii-models.json",
            config_loader=lambda: self.cfg,
        )
        self.catalog._write_cache({
            "fetched_at": time.time(), "source": "test",
            "models": [{"id": "big-pickle", "name": "Big Pickle"}, {"id": "muse-ember-1.1-free", "name": "Muse"}],
        })
        self.seen_payloads: list[dict] = []
        self.seen_files: list[list[str] | None] = []

        async def attempt(cfg, prompt, model_id, proxy, files=None):
            self.seen_payloads.append({"prompt": prompt, "model": model_id, "files": files})
            self.seen_files.append(files)
            if "weather" in prompt.lower():
                yield ("text", '{"tool_calls":[{"name":"get_weather","arguments":{"city":"Jakarta"}}]}')
            else:
                yield ("text", "hello")
            yield ("usage", {"input": 2, "output": 1, "reason": "stop"})

        engine = IiiEngine(self.catalog, config_loader=lambda: self.cfg, attempt_fn=attempt)
        runtime = IiiRuntime(catalog=self.catalog, engine=engine)
        self.server = RelayServer(("127.0.0.1", 0), runtime)
        self.server.start_loop()
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{int(self.server.server_address[1])}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.server.stop_loop()
        super().tearDown()

    def test_auth_and_tools_and_multimodal(self) -> None:
        status, _ = _http(self.base + "/v1/models")
        self.assertEqual(status, 401)
        status, _ = _http(self.base + "/v1/models", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        status, _ = _http(self.base + "/v1/models", headers={"Authorization": "Bearer secret-token"})
        self.assertEqual(status, 200)
        status, _ = _http(self.base + "/v1/models", headers={"X-API-Key": "secret-token"})
        self.assertEqual(status, 200)
        # Health stays public for local monitoring and reports auth/monitor.
        status, body = _http(self.base + "/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertTrue(health["auth"])
        self.assertEqual(health["monitor"]["interval_s"], 300.0)
        self.assertIn("last_check_at", health["monitor"])
        # POST without auth is rejected before reading the body.
        status, _ = _http(self.base + "/v1/chat/completions", {"model": "big-pickle", "messages": []})
        self.assertEqual(status, 401)

        auth = {"Authorization": "Bearer secret-token"}
        status, body = _http(self.base + "/v1/chat/completions", {
            "model": "big-pickle",
            "messages": [{"role": "user", "content": "What is the weather?"}],
            "tools": TOOLS,
            "temperature": 0.2,
            "max_tokens": 64,
        }, headers=auth)
        self.assertEqual(status, 200)
        data = json.loads(body)
        msg = data["choices"][0]["message"]
        self.assertEqual(data["choices"][0]["finish_reason"], "tool_calls")
        self.assertIsNone(msg["content"])
        self.assertEqual(msg["tool_calls"][0]["function"]["name"], "get_weather")
        self.assertIn("TOOLS AVAILABLE", self.seen_payloads[-1]["prompt"])
        self.assertIn("64 tokens", self.seen_payloads[-1]["prompt"])

        # Tool-enabled streaming uses buffered SSE with tool_call deltas.
        status, body = _http(self.base + "/v1/chat/completions", {
            "model": "big-pickle",
            "messages": [{"role": "user", "content": "weather please"}],
            "tools": TOOLS,
            "stream": True,
        }, headers=auth)
        self.assertEqual(status, 200)
        events = [line[6:] for line in body.decode("utf-8").splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        objs = [json.loads(e) for e in events[:-1]]
        self.assertEqual(objs[-1]["choices"][0]["finish_reason"], "tool_calls")
        self.assertIn("tool_calls", objs[1]["choices"][0]["delta"])

        # Multimodal image: materialised temp file is passed to the attempt and removed after.
        status, body = _http(self.base + "/v1/chat/completions", {
            "model": "big-pickle",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "hello"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG_1PX}},
            ]}],
        }, headers=auth)
        self.assertEqual(status, 200)
        files = self.seen_payloads[-1]["files"]
        self.assertEqual(len(files), 1)
        self.assertFalse(Path(files[0]).exists())  # cleaned up after the request
        self.assertEqual(self.seen_payloads[-1]["model"], "big-pickle")

    def test_fetch_models_and_sync_helpers(self) -> None:
        status, body = _http(self.base + "/v1/models", headers={"Authorization": "Bearer secret-token"})
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in json.loads(body)["data"]], ["big-pickle", "muse-ember-1.1-free"])
        ids = fetch_relay_model_ids(self.base, token="secret-token")
        self.assertEqual(ids, ["big-pickle", "muse-ember-1.1-free"])

        payload = prepare_payload({
            "messages": [{"role": "user", "content": "hi"}],
            "tools": TOOLS, "tool_choice": "auto", "temperature": 0.5, "max_tokens": 10, "stop": ["x"],
        })
        self.assertEqual(payload["tools"], TOOLS)
        self.assertEqual(payload["temperature"], 0.5)
        self.assertEqual(payload["max_tokens"], 10)
        self.assertEqual(payload["stop"], ["x"])

        # Auto-sync helper updates a temp 9Router DB and skips if already in sync.
        db = self._make_ninerouter_db()
        self.cfg.nine_router_db = str(db)
        self.cfg.sync_nine_router = True
        result = self.server.maybe_sync_nine_router(self.cfg)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["new"], ["iii/big-pickle", "iii/muse-ember-1.1-free"])
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertEqual(current_combo_models(db, "iii"), ["iii/big-pickle", "iii/muse-ember-1.1-free"])
        self.assertIsNone(self.server.maybe_sync_nine_router(self.cfg))

    def _make_ninerouter_db(self) -> Path:
        db = self.home / "data.sqlite"
        con = sqlite3.connect(str(db))
        con.executescript("""
            CREATE TABLE combos (id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, kind TEXT, models TEXT NOT NULL, createdAt TEXT NOT NULL, updatedAt TEXT NOT NULL);
            CREATE TABLE providerConnections (id TEXT PRIMARY KEY, provider TEXT NOT NULL, authType TEXT NOT NULL, name TEXT, email TEXT, priority INTEGER, isActive INTEGER DEFAULT 1, data TEXT NOT NULL, createdAt TEXT NOT NULL, updatedAt TEXT NOT NULL);
        """)
        con.execute(
            "INSERT INTO combos VALUES (?,?,?,?,?,?)",
            ("combo-1", "iii", None, json.dumps(["iii/old-a", "iii/old-b"]), "t0", "t0"),
        )
        data = {
            "defaultModel": "old-a",
            "providerSpecificData": {"prefix": "iii", "baseUrl": "http://127.0.0.1:30200/v1"},
        }
        con.execute(
            "INSERT INTO providerConnections VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("conn-1", "openai-compatible-chat-x", "apikey", "III Relay", None, 1, 1, json.dumps(data), "t0", "t0"),
        )
        other = {"defaultModel": "x", "providerSpecificData": {"prefix": "other"}}
        con.execute(
            "INSERT INTO providerConnections VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("conn-2", "openai-compatible-chat-y", "apikey", "Other", None, 1, 1, json.dumps(other), "t0", "t0"),
        )
        con.commit()
        con.close()
        return db

    def test_sync_dry_run_backup_and_connection(self) -> None:
        db = self._make_ninerouter_db()
        dry = sync_nine_router_combo(db, ["big-pickle"], combo_name="iii", prefix="iii", default_model="big-pickle", dry_run=True)
        self.assertEqual(dry["new"], ["iii/big-pickle"])
        self.assertEqual(dry["backup"], "")
        self.assertEqual(current_combo_models(db, "iii"), ["iii/old-a", "iii/old-b"])

        result = sync_nine_router_combo(db, ["big-pickle", "muse-ember-1.1-free"], combo_name="iii", prefix="iii", default_model="big-pickle")
        self.assertTrue(result["changed"])
        self.assertEqual(result["connections_updated"], 1)
        self.assertTrue(Path(result["backup"]).is_file())
        con = sqlite3.connect(str(db))
        row = con.execute("SELECT models, updatedAt FROM combos WHERE name='iii'").fetchone()
        self.assertEqual(json.loads(row[0]), ["iii/big-pickle", "iii/muse-ember-1.1-free"])
        self.assertNotEqual(row[1], "t0")
        conns = dict(con.execute("SELECT id, data FROM providerConnections").fetchall())
        self.assertEqual(json.loads(conns["conn-1"])["defaultModel"], "big-pickle")
        self.assertEqual(json.loads(conns["conn-2"])["defaultModel"], "x")
        con.close()
        # The backup holds the pre-change combo.
        bcon = sqlite3.connect(result["backup"])
        old = json.loads(bcon.execute("SELECT models FROM combos WHERE name='iii'").fetchone()[0])
        bcon.close()
        self.assertEqual(old, ["iii/old-a", "iii/old-b"])
        # A second sync with identical content is a no-op (no extra backup).
        again = sync_nine_router_combo(db, ["big-pickle", "muse-ember-1.1-free"], combo_name="iii", prefix="iii", default_model="big-pickle")
        self.assertFalse(again["changed"])
        self.assertEqual(again["backup"], "")
        self.assertEqual(again["connections_updated"], 0)
        self.assertEqual(sorted(p.name for p in db.parent.glob("data.sqlite.bak-*")), [Path(result["backup"]).name])

        with self.assertRaises(ValueError):
            sync_nine_router_combo(db, [], combo_name="iii")
        with self.assertRaises(ValueError):
            sync_nine_router_combo(db, ["x"], combo_name="missing")
        with self.assertRaises(FileNotFoundError):
            sync_nine_router_combo(self.home / "nope.sqlite", ["x"])

    def test_default_db_resolution(self) -> None:
        explicit = self.home / "explicit.sqlite"
        explicit.write_bytes(b"")
        self.assertEqual(default_9router_db(str(explicit)), explicit)
        # Missing paths still return the first candidate so errors are clear.
        self.assertIsNotNone(default_9router_db(""))


if __name__ == "__main__":
    unittest.main()
