"""Smoke tests for the gretong reimplementation (stdlib unittest only)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="gretong-tests-")
os.environ["GRETONG_HOME"] = _TMP
# Keep the smoke tests hermetic: the III engine has its own test module.
os.environ["III_DISABLED"] = "1"

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from gretong.catalog import Catalog, Offer, parse_model_ids, short_name  # noqa: E402
from gretong.combos import ComboRouter, find_combo  # noqa: E402
from gretong.config import Combo, Config  # noqa: E402
from gretong.egress import BurnStore, Egress, parse_proxy, route_summary  # noqa: E402
from gretong.mailbox import MailStore, extract_verification  # noqa: E402
from gretong.paths import ensure_home, self_command  # noqa: E402
from gretong.prompts import apply_to_messages, directives, normalize_mode  # noqa: E402
from gretong.redact import redact  # noqa: E402
from gretong.server import ERROR_ALL_LANES, GatewayError, create_app, openai_to_anthropic, anthropic_to_openai  # noqa: E402
from gretong.update import is_newer, parse_version  # noqa: E402
from gretong.upstream import build_payload  # noqa: E402
from gretong.vault import Account, Pool, Vault  # noqa: E402


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="grt-case-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        ensure_home()

    def tearDown(self) -> None:
        os.environ["GRETONG_HOME"] = _TMP
        shutil.rmtree(self.home, ignore_errors=True)


class ConfigTests(BaseCase):
    def test_defaults_written_compact(self) -> None:
        cfg = Config.load()
        self.assertEqual(cfg.port, 20218)
        self.assertTrue(cfg.farming_enabled)
        raw = (self.home / "store" / "config.json").read_text(encoding="utf-8")
        self.assertEqual(
            raw,
            '{"port":20218,"farming_enabled":true,"caveman":"off","rtk":false,"ponytail":"off","models":[],"combos":[]}',
        )

    def test_combo_roundtrip(self) -> None:
        cfg = Config.load()
        cfg.combos.append(Combo(name="mix", models=["@grt/a", "@grt/b"], rotate=True, sticky=2))
        cfg.save()
        again = Config.load()
        self.assertEqual(again.combo("mix").models, ["@grt/a", "@grt/b"])
        self.assertEqual(again.combo("mix").sticky, 2)


class CatalogTests(BaseCase):
    def test_short_name(self) -> None:
        self.assertEqual(short_name("@cf/qwen/qwen3.8-27b"), "@grt/qwen3.8-27b")
        self.assertEqual(short_name("@grt/qwen3.8-27b"), "@grt/qwen3.8-27b")

    def test_parse_envelopes(self) -> None:
        self.assertEqual(parse_model_ids({"data": [{"id": "@cf/a/b"}]}), ["@cf/a/b"])
        self.assertEqual(parse_model_ids({"result": [{"name": "@cf/c/d"}]}), ["@cf/c/d"])
        self.assertEqual(parse_model_ids([{"model": "@cf/e/f"}]), ["@cf/e/f"])

    def test_seed_ingest_get(self) -> None:
        cat = Catalog()
        offers = cat.seed()
        self.assertIn("@grt/qwen3.8-27b", offers)
        cat.ingest(["@cf/meta/llama-3-8b"])
        got = cat.get("@grt/llama-3-8b")
        self.assertIsInstance(got, Offer)
        self.assertEqual(got.raw, "@cf/meta/llama-3-8b")

    def test_missing_returns_none(self) -> None:
        self.assertIsNone(Catalog().get("@grt/nope"))


class PromptTests(BaseCase):
    def test_modes(self) -> None:
        self.assertEqual(normalize_mode("FULL"), "full")
        self.assertEqual(normalize_mode("weird"), "off")
        self.assertEqual(len(directives("full", True, "lite")), 3)

    def test_apply_appends_or_inserts(self) -> None:
        msgs = [{"role": "system", "content": "base"}, {"role": "user", "content": "hi"}]
        out = apply_to_messages(msgs, caveman="lite")
        self.assertTrue(out[0]["content"].startswith("base\n\n"))
        out2 = apply_to_messages([{"role": "user", "content": "hi"}], ponytail="full")
        self.assertEqual(out2[0]["role"], "system")
        self.assertEqual(len(out2), 2)

    def test_off_is_identity(self) -> None:
        msgs = [{"role": "user", "content": "hi"}]
        self.assertEqual(apply_to_messages(msgs), msgs)


class VaultTests(BaseCase):
    def test_roundtrip_and_pool_ops(self) -> None:
        pool = Pool()
        pool.ensure_file()
        self.assertTrue(pool.vault.exists())
        self.assertTrue(pool.vault.path.read_bytes().startswith(b"GRT2"))
        acc = Account(email="a@example.com", password="pw", api_token="cfut_abc", account_id="acct1")
        pool.add(acc)
        got = pool.acquire()
        self.assertEqual(got.id, acc.id)
        pool.park(acc.id, 60, "rate limited")
        self.assertIsNone(pool.acquire())
        # A late success must not clear an active cooldown set by another
        # request; explicit requeue (or cooldown expiry) restores availability.
        pool.mark_success(acc.id)
        self.assertIsNone(pool.acquire())
        self.assertEqual(pool.requeue(acc.id), 1)
        self.assertIsNotNone(pool.acquire())
        pool.burn(acc.id, "bad token")
        self.assertEqual(pool.stats()["burned"], 1)
        self.assertIsNone(pool.acquire())
        self.assertTrue(pool.remove(acc.id))

    def test_legacy_pool_is_preserved(self) -> None:
        vault = Vault()
        vault.path.write_bytes(b"legacy-bytes-not-grt2")
        self.assertEqual(vault.load(), [])
        backups = list(vault.dir.glob("pool.enc.legacy-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"legacy-bytes-not-grt2")


class ComboTests(BaseCase):
    def test_rotate_and_sticky(self) -> None:
        router = ComboRouter()
        combo = Combo(name="mix", models=["@grt/a", "@grt/b"], rotate=True, sticky=2)
        order = [router.next_model(combo) for _ in range(6)]
        self.assertEqual(order, ["@grt/a", "@grt/a", "@grt/b", "@grt/b", "@grt/a", "@grt/a"])
        plan = router.plan(combo)
        self.assertEqual(len(plan.models), 2)

    def test_no_rotate_always_first(self) -> None:
        router = ComboRouter()
        combo = Combo(name="fix", models=["@grt/a", "@grt/b"], rotate=False, sticky=1)
        self.assertEqual([router.next_model(combo) for _ in range(3)], ["@grt/a"] * 3)

    def test_find_combo_accepts_prefix(self) -> None:
        cfg = Config(combos=[Combo(name="mix", models=["@grt/a"])])
        self.assertIsNotNone(find_combo(cfg, "@grt/mix"))
        self.assertIsNotNone(find_combo(cfg, "mix"))
        self.assertIsNone(find_combo(cfg, "@grt/other"))


class MailTests(BaseCase):
    def test_extract_code_and_link(self) -> None:
        code, link = extract_verification("Your verification code is 482913. Thanks")
        self.assertEqual(code, "482913")
        self.assertEqual(link, "")
        code, link = extract_verification("Click https://dash.cloudflare.com/verify?token=abc123 to confirm")
        self.assertEqual(link, "https://dash.cloudflare.com/verify?token=abc123")
        self.assertEqual(code, "abc123")

    def test_mailstore_cooldown(self) -> None:
        store = MailStore(0)
        store.remember_domains(["a.test", "b.test"])
        store.refuse("a.test")
        self.assertFalse(store.available("a.test"))
        self.assertTrue(store.available("b.test"))
        self.assertEqual(store.available_domains(["a.test", "b.test"]), ["b.test"])
        store.quarantine("b.test")
        self.assertFalse(store.available("b.test"))
        self.assertTrue(store.path.exists())


class EgressTests(BaseCase):
    def test_parse_proxy(self) -> None:
        r = parse_proxy("socks5://127.0.0.1:25344")
        self.assertEqual(r.kind, "socks5")
        self.assertEqual(parse_proxy("127.0.0.1:8080").kind, "http")
        self.assertTrue(parse_proxy("").is_direct)

    def test_burn_store(self) -> None:
        burn = BurnStore()
        route = parse_proxy("http://127.0.0.1:9")
        route.ip = "203.0.113.9"
        self.assertFalse(burn.route_burned(route))
        burn.burn_route(route, "probe failed")
        self.assertTrue(burn.route_burned(route))
        self.assertTrue(burn.network_burned("203.0.113.9"))

    def test_routes_file_and_summary(self) -> None:
        (self.home / "proxies.txt").write_text("# comment\nhttp://127.0.0.1:8080\n", encoding="utf-8")
        routes = Egress().load_routes()
        self.assertEqual(len(routes), 2)
        self.assertIn("1 proxy route", route_summary(routes))
        self.assertIn("direct connection only", route_summary([routes[-1]]))

    def test_direct_when_no_proxies(self) -> None:
        routes = Egress().load_routes()
        self.assertEqual(len(routes), 1)
        self.assertTrue(routes[0].is_direct)


class RedactTests(unittest.TestCase):
    def test_redact(self) -> None:
        out = redact("token cfut_abcdef123456 for user.person@example.com Bearer supersecret")
        self.assertNotIn("user.person", out)
        self.assertNotIn("supersecret", out)
        self.assertNotIn("abcdef123456", out)


class UpdateTests(unittest.TestCase):
    def test_versions(self) -> None:
        self.assertEqual(parse_version("v1.0.3"), (1, 0, 3))
        self.assertTrue(is_newer("1.0.4", "1.0.3"))
        self.assertFalse(is_newer("1.0.3", "1.0.3"))

    def test_self_command_source_and_frozen(self) -> None:
        args = ("serve", "--port", "20999")
        self.assertEqual(self_command(*args), [sys.executable, "-m", "gretong", *args])
        sys.frozen = True  # type: ignore[attr-defined]
        try:
            self.assertEqual(self_command(*args), [sys.executable, *args])
        finally:
            delattr(sys, "frozen")


class ConversionTests(BaseCase):
    def test_build_payload_allowed_and_prompts(self) -> None:
        body = {"messages": [{"role": "user", "content": "hi"}], "temperature": 0.2, "unknown": 1, "stream": True}
        out = build_payload(body, caveman="lite")
        self.assertEqual(out["temperature"], 0.2)
        self.assertNotIn("unknown", out)
        self.assertNotIn("stream", out)  # upstream sets stream explicitly
        self.assertEqual(out["messages"][0]["role"], "system")

    def test_anthropic_request(self) -> None:
        body = {
            "model": "@grt/a",
            "system": [{"type": "text", "text": "sys"}],
            "max_tokens": 64,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "f", "input": {"x": 1}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
            ],
            "tools": [{"name": "f", "description": "d", "input_schema": {"type": "object"}}],
        }
        out = anthropic_to_openai(body, Config())
        self.assertEqual(out["messages"][0], {"role": "system", "content": "sys"})
        self.assertEqual(out["max_tokens"], 64)
        roles = [m["role"] for m in out["messages"]]
        self.assertIn("assistant", roles)
        self.assertIn("tool", roles)
        self.assertEqual(out["tools"][0]["function"]["name"], "f")

    def test_anthropic_response(self) -> None:
        data = {
            "id": "chatcmpl-1",
            "choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }
        out = openai_to_anthropic(data, "@grt/a")
        self.assertEqual(out["type"], "message")
        self.assertEqual(out["content"][0]["text"], "hello")
        self.assertEqual(out["stop_reason"], "end_turn")
        self.assertEqual(out["usage"]["output_tokens"], 2)


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="grt-case-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        ensure_home()

    def tearDown(self) -> None:
        os.environ["GRETONG_HOME"] = _TMP
        shutil.rmtree(self.home, ignore_errors=True)

    async def _client(self, config: Config | None = None) -> TestClient:
        cfg = config or Config.load()
        cfg.farming_enabled = False
        cfg.save()
        app = create_app(cfg)
        client = TestClient(TestServer(app))
        await client.start_server()
        return client

    async def test_models_and_errors(self) -> None:
        cfg = Config.load()
        cfg.farming_enabled = False
        cfg.combos = [Combo(name="mix", models=["foo"])]
        cfg.save()
        Catalog().seed()
        Catalog().ingest(["@cf/meta/llama-3-8b"])
        client = await self._client(cfg)
        try:
            r = await client.get("/v1/models")
            self.assertEqual(r.status, 200)
            data = await r.json()
            ids = [m["id"] for m in data["data"]]
            self.assertIn("@grt/mix", ids)
            self.assertIn("@grt/llama-3-8b", ids)
            self.assertEqual(data["object"], "list")

            r = await client.get("/")
            self.assertEqual(r.status, 404)

            r = await client.post("/v1/chat/completions", data=b"not json", headers={"Content-Type": "application/json"})
            self.assertEqual(r.status, 400)
            self.assertEqual(await r.text(), "invalid JSON body")

            r = await client.post("/v1/chat/completions", json={"messages": []})
            self.assertEqual(r.status, 400)
            self.assertEqual(await r.text(), "missing model")

            r = await client.post("/v1/chat/completions", json={"model": "foo", "messages": []})
            self.assertEqual(r.status, 400)
            body = json.loads(await r.text())
            self.assertEqual(body["error"]["code"], "GRT_NOT_A_GRT_MODEL")
            self.assertEqual(r.headers["Content-Type"], "text/plain; charset=utf-8")

            r = await client.post("/v1/chat/completions", json={"model": "@grt/nope", "messages": []})
            self.assertEqual(r.status, 404)
            body = json.loads(await r.text())
            self.assertEqual(body["error"]["code"], "GRT_MODEL_GONE")
            self.assertIn("@grt/nope is no longer available", body["error"]["message"])

            # exists in catalog, not listed in enabled models
            cfg = Config.load()
            cfg.models = ["@grt/qwen3.8-27b"]
            cfg.save()
            r = await client.post("/v1/chat/completions", json={"model": "@grt/llama-3-8b", "messages": []})
            self.assertEqual(r.status, 400)
            body = json.loads(await r.text())
            self.assertEqual(body["error"]["code"], "GRT_MODEL_NOT_ENABLED")

            # enabled model, empty pool -> all lanes failed
            r = await client.post("/v1/chat/completions", json={"model": "@grt/qwen3.8-27b", "messages": []})
            self.assertEqual(r.status, 503)
            body = json.loads(await r.text())
            self.assertEqual(body, ERROR_ALL_LANES)

            # combo whose members all fail
            r = await client.post("/v1/chat/completions", json={"model": "@grt/mix", "messages": []})
            self.assertEqual(r.status, 503)
            self.assertEqual(json.loads(await r.text()), ERROR_ALL_LANES)

            r = await client.post("/v1/chat/completions", json={"model": "@grt/mix", "stream": True, "messages": []})
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "text/event-stream")
            text = await r.text()
            self.assertTrue(text.startswith("data: {"))
            payload = json.loads(text[len("data: "):].strip())
            self.assertEqual(payload, ERROR_ALL_LANES)

            r = await client.post("/v1/messages", json={"model": "@grt/mix", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(r.status, 503)
            body = await r.json()
            self.assertEqual(body["type"], "error")
            self.assertEqual(body["error"]["type"], "overloaded_error")
        finally:
            await client.close()


def load_tests(loader, tests, pattern):  # noqa: ANN001
    suite = unittest.TestSuite()
    for case in (ConfigTests, CatalogTests, PromptTests, VaultTests, ComboTests, MailTests, EgressTests, RedactTests, UpdateTests, ConversionTests, ServerTests):
        suite.addTests(loader.loadTestsFromTestCase(case))
    return suite
