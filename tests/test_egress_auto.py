"""Tests for the zero-config local egress supervisor and auto_egress pool."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from gretong import egress_supervisor as es  # noqa: E402
from gretong import iii as iii_module  # noqa: E402
from gretong.cli import cmd_iii  # noqa: E402
from gretong.iii import IiiConfig, effective_exits  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_direct_config(home: Path, **overrides) -> Path:
    data = {
        "private_key": "test-private-key",
        "endpoint_v4": "162.159.198.2",
        "endpoint_v6": "",
        "endpoint_h2_v4": "162.159.198.2",
        "endpoint_h2_v6": "",
        "id": "device-id",
        "access_token": "token",
        "ipv4": "172.16.0.2",
        "ipv6": "",
    }
    data.update(overrides)
    path = home / "egress" / "usque-direct.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class _FakeProc:
    def __init__(self, pid: int, argv: list[str]) -> None:
        self.pid = pid
        self.argv = list(argv)
        self.returncode: int | None = None
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class _Spawner:
    """Injected replacement for _spawn_detached (never starts real processes)."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], Path, _FakeProc]] = []
        self.procs: list[_FakeProc] = []
        self.on_spawn = None
        self._pid = 40000

    def __call__(self, argv: list[str], log_path: Path) -> _FakeProc:
        self._pid += 1
        proc = _FakeProc(self._pid, argv)
        self.calls.append((list(argv), Path(log_path), proc))
        self.procs.append(proc)
        if self.on_spawn is not None:
            self.on_spawn(proc, list(argv))
        return proc


class _StubServer:
    """One-thread local TCP responder for proxy/probe/forwarder tests."""

    def __init__(self, handler) -> None:  # noqa: ANN001
        self.handler = handler
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.port = int(self.sock.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self.handler(conn)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.5)


def _echo(conn: socket.socket) -> None:
    conn.settimeout(2.0)
    try:
        while True:
            data = conn.recv(4096)
            if not data:
                return
            conn.sendall(data)
    except OSError:
        return


def _http_connect_echo(conn: socket.socket) -> None:
    conn.settimeout(2.0)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 4096:
        chunk = conn.recv(1024)
        if not chunk:
            return
        data += chunk
    if not data.startswith(b"CONNECT "):
        return
    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    _echo(conn)


def _socks_echo(conn: socket.socket) -> None:
    conn.settimeout(2.0)
    if conn.recv(3) != b"\x05\x01\x00":
        return
    conn.sendall(b"\x05\x00")
    head = conn.recv(4)
    if len(head) < 4 or head[0] != 5 or head[3] != 3:
        return
    length = conn.recv(1)[0]
    conn.recv(length + 2)
    conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
    _echo(conn)


class _HomeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_home = os.environ.get("GRETONG_HOME")
        self._saved_env = {k: os.environ.get(k) for k in ("III_AUTO_EGRESS",)}
        self.home = Path(tempfile.mkdtemp(prefix="grt-egress-auto-"))
        os.environ["GRETONG_HOME"] = str(self.home)
        self.tor_port = _free_port()
        self.ctrl_port = _free_port()
        self.direct_port = _free_port()
        self.chain_port = _free_port()
        self.fwd_port = _free_port()

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._saved_home is None:
            os.environ.pop("GRETONG_HOME", None)
        else:
            os.environ["GRETONG_HOME"] = self._saved_home
        shutil.rmtree(self.home, ignore_errors=True)

    def _cfg(self, **overrides):
        values = dict(
            auto_egress=True,
            transport="direct",
            include_warp=False,
            exits=[],
            tor_socks_url=f"socks5h://127.0.0.1:{self.tor_port}",
            tor_control_url=f"127.0.0.1:{self.ctrl_port}",
            usque_exits=[f"http://127.0.0.1:{self.chain_port}"],
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    def _supervisor(self, cfg, *, spawner=None, probe=None, tools=None, **kwargs):
        spawner = spawner or _Spawner()
        sup = es.EgressSupervisor(
            load_config=lambda: cfg,
            home=self.home,
            probe=probe or (lambda url: False),
            spawn=spawner,
            tools=tools or {"tor": r"C:\fake\tor.exe", "usque": r"C:\fake\usque.exe"},
            forwarder_port=kwargs.pop("forwarder_port", 0),
            direct_port=kwargs.pop("direct_port", self.direct_port),
            unready_grace_s=kwargs.pop("unready_grace_s", 0.0),
            **kwargs,
        )
        self.addCleanup(sup.stop)
        return sup, spawner


class ConfigAndPoolTests(_HomeCase):
    def test_auto_egress_default_json_env_and_cli(self) -> None:
        self.assertTrue(IiiConfig().auto_egress)
        self.assertTrue(IiiConfig().to_dict()["auto_egress"])
        path = IiiConfig.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"auto_egress": False}), encoding="utf-8")
        self.assertFalse(IiiConfig.load().auto_egress)
        path.write_text(json.dumps({"auto_egress": True}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"III_AUTO_EGRESS": "0"}, clear=False):
            self.assertFalse(IiiConfig.load().auto_egress)
        with mock.patch.dict(os.environ, {"III_AUTO_EGRESS": "1"}, clear=False):
            self.assertTrue(IiiConfig.load().auto_egress)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_iii(["set", "auto_egress", "off"]), 0)
        self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["auto_egress"])
        self.assertFalse(IiiConfig.load().auto_egress)

    def test_managed_urls_merge_into_effective_exits(self) -> None:
        state = {
            "version": 1,
            "urls": [
                "socks5h://127.0.0.1:19050",
                "http://127.0.0.1:45102",
                "http://127.0.0.1:45102",
            ],
            "methods": {},
        }
        path = es.state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
        cfg = IiiConfig(
            enabled=True, exits=[], include_warp=False, include_tor=False, include_usque=False,
        )
        self.assertEqual(
            effective_exits(cfg),
            ["socks5h://127.0.0.1:19050", "http://127.0.0.1:45102"],
        )
        # Explicit exits stay first and deduplicate against managed URLs.
        cfg.exits = ["http://127.0.0.1:45102"]
        self.assertEqual(
            effective_exits(cfg),
            ["http://127.0.0.1:45102", "socks5h://127.0.0.1:19050"],
        )
        cfg.exits = []
        cfg.auto_egress = False
        self.assertEqual(effective_exits(cfg), [])
        cfg.auto_egress = True
        cfg.transport = "cli"
        self.assertEqual(effective_exits(cfg), [])

    def test_missing_or_corrupt_state_is_ignored(self) -> None:
        cfg = IiiConfig(enabled=True, exits=[], include_warp=False)
        self.assertEqual(effective_exits(cfg), [])
        path = es.state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(es.managed_exit_urls(), [])
        self.assertEqual(es.managed_state(), {})
        self.assertEqual(effective_exits(cfg), [])
        path.write_text(json.dumps({"urls": "not-a-list"}), encoding="utf-8")
        self.assertEqual(es.managed_exit_urls(), [])


class ProbeAndCommandTests(_HomeCase):
    def test_protocol_probe_accepts_only_ready_proxies(self) -> None:
        def socks_ok(conn: socket.socket) -> None:
            if conn.recv(3) == b"\x05\x01\x00":
                conn.sendall(b"\x05\x00")

        def socks_no(conn: socket.socket) -> None:
            if conn.recv(3) == b"\x05\x01\x00":
                conn.sendall(b"\x05\x01")

        def http_ok(conn: socket.socket) -> None:
            if conn.recv(4096).startswith(b"CONNECT opencode.ai:443 "):
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

        def http_503(conn: socket.socket) -> None:
            if conn.recv(4096).startswith(b"CONNECT "):
                conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\n\r\n")

        def stalled(conn: socket.socket) -> None:
            if conn.recv(4096):
                time.sleep(0.6)

        good_socks = _StubServer(socks_ok)
        bad_socks = _StubServer(socks_no)
        good_http = _StubServer(http_ok)
        bad_http = _StubServer(http_503)
        stall = _StubServer(stalled)
        for stub in (good_socks, bad_socks, good_http, bad_http, stall):
            self.addCleanup(stub.close)
        self.assertTrue(es.local_exit_ready(f"socks5h://127.0.0.1:{good_socks.port}"))
        self.assertFalse(es.local_exit_ready(f"socks5h://127.0.0.1:{bad_socks.port}"))
        self.assertTrue(es.local_exit_ready(f"http://127.0.0.1:{good_http.port}"))
        self.assertFalse(es.local_exit_ready(f"http://127.0.0.1:{bad_http.port}"))
        self.assertFalse(es.local_exit_ready(f"http://127.0.0.1:{stall.port}", timeout=0.25))
        self.assertFalse(es.local_exit_ready(f"http://127.0.0.1:{_free_port()}"))

    def test_command_builders_and_chain_config(self) -> None:
        tor = es.tor_argv(r"C:\bin\tor.exe", 9150, 9151, r"C:\home\tor-data", r"C:\home\tor.log")
        self.assertEqual(tor[0], r"C:\bin\tor.exe")
        self.assertIn("--SocksPort", tor)
        self.assertIn("127.0.0.1:9150", tor)
        self.assertIn("--ControlPort", tor)
        self.assertIn("127.0.0.1:9151", tor)
        self.assertIn("--CookieAuthentication", tor)
        self.assertIn("0", tor)
        self.assertIn("--DataDirectory", tor)

        reg = es.usque_register_argv(r"C:\bin\usque.exe", r"C:\home\usque-direct.json", "gretong-auto")
        self.assertEqual(reg[:2], [r"C:\bin\usque.exe", "register"])
        self.assertIn("-a", reg)
        self.assertIn("-n", reg)
        self.assertIn("gretong-auto", reg)

        direct = es.usque_proxy_argv(r"C:\bin\usque.exe", r"C:\home\usque-direct.json", 41000)
        self.assertIn("http-proxy", direct)
        self.assertIn("--http2", direct)
        self.assertIn("--always-reconnect", direct)
        self.assertEqual(direct[direct.index("-p") + 1], "41000")
        self.assertNotIn("-P", direct)

        chain = es.usque_proxy_argv(
            r"C:\bin\usque.exe", r"C:\home\usque-chain.json", 55102, connect_port=41980,
        )
        self.assertEqual(chain[chain.index("-P") + 1], "41980")
        self.assertEqual(chain[chain.index("-p") + 1], "55102")

        raw = {"private_key": "k", "endpoint_v4": "162.159.198.2", "endpoint_h2_v4": "162.159.198.2"}
        payload = es.chain_config_payload(raw)
        self.assertEqual(payload["endpoint_h2_v4"], "127.0.0.1")
        self.assertEqual(payload["endpoint_h2_v6"], "")
        self.assertEqual(payload["private_key"], "k")
        self.assertEqual(raw["endpoint_h2_v4"], "162.159.198.2")
        self.assertEqual(es.chain_edge_target(raw), ("162.159.198.2", 443))
        self.assertEqual(es.chain_edge_target({"endpoint_v4": ""}), es.CHAIN_EDGE_FALLBACK)
        self.assertTrue(es.valid_usque_config(raw))
        self.assertFalse(es.valid_usque_config({"private_key": "k"}))

    def test_managed_tor_helper_uses_state_url_and_control(self) -> None:
        alt_url = "socks5h://127.0.0.1:19660"
        alt_control = "127.0.0.1:19661"
        es.state_path().parent.mkdir(parents=True, exist_ok=True)
        es.state_path().write_text(json.dumps({
            "version": 1,
            "urls": [alt_url],
            "methods": {"tor": {"url": alt_url, "control": alt_control}},
        }), encoding="utf-8")
        cfg = IiiConfig(
            enabled=True, exits=[], include_warp=False,
            tor_socks_url="socks5h://127.0.0.1:9150", tor_control_url="127.0.0.1:9151",
            rotate_on_limit=True, transport="direct",
        )
        self.assertTrue(iii_module._is_tor_exit(cfg, alt_url))
        self.assertEqual(iii_module._tor_control_endpoint(cfg, alt_url), alt_control)
        self.assertTrue(iii_module._is_local_auto_proxy(cfg, alt_url))
        self.assertIn(alt_url, effective_exits(cfg))
        # The configured Tor URL keeps using the configured control endpoint.
        self.assertEqual(
            iii_module._tor_control_endpoint(cfg, "socks5h://127.0.0.1:9150"),
            "127.0.0.1:9151",
        )
        cfg.auto_egress = False
        self.assertFalse(iii_module._is_tor_exit(cfg, alt_url))
        self.assertEqual(iii_module._tor_control_endpoint(cfg, alt_url), "")
        self.assertFalse(iii_module._is_local_auto_proxy(cfg, alt_url))
        self.assertNotIn(alt_url, effective_exits(cfg))


class ForwarderTests(_HomeCase):
    def test_forwarder_tunnels_through_http_and_socks_upstreams_with_fallback(self) -> None:
        http_stub = _StubServer(_http_connect_echo)
        socks_stub = _StubServer(_socks_echo)
        self.addCleanup(http_stub.close)
        self.addCleanup(socks_stub.close)
        dead = _free_port()
        for candidates in (
            [f"http://127.0.0.1:{dead}", f"http://127.0.0.1:{http_stub.port}"],
            [f"socks5://127.0.0.1:{dead}", f"socks5://127.0.0.1:{socks_stub.port}"],
            [f"http://127.0.0.1:{http_stub.port}"],
        ):
            fwd = es.ConnectForwarder(
                lambda c=list(candidates): c, ("edge.example", 443), port=0, connect_timeout=1.0,
            )
            port = fwd.start()
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as client:
                    client.settimeout(3.0)
                    client.sendall(b"ping-through-chain")
                    got = b""
                    while len(got) < len(b"ping-through-chain"):
                        chunk = client.recv(4096)
                        if not chunk:
                            break
                        got += chunk
                self.assertEqual(got, b"ping-through-chain")
                self.assertEqual(fwd._last_upstream, candidates[-1])
            finally:
                fwd.stop()

    def test_forwarder_without_upstream_closes_client(self) -> None:
        fwd = es.ConnectForwarder(lambda: [f"http://127.0.0.1:{_free_port()}"], ("edge.example", 443), port=0, connect_timeout=0.4)
        port = fwd.start()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2.0) as client:
                client.settimeout(3.0)
                self.assertEqual(client.recv(1), b"")
        finally:
            fwd.stop()


class SupervisorTests(_HomeCase):
    def test_auto_off_writes_empty_state_and_spawns_nothing(self) -> None:
        sup, spawner = self._supervisor(self._cfg(auto_egress=False), probe=lambda url: True)
        state = sup.tick()
        self.assertFalse(state["auto"])
        self.assertEqual(state["urls"], [])
        self.assertEqual(state["methods"], {})
        self.assertEqual(spawner.calls, [])
        self.assertEqual(es.managed_exit_urls(), [])

    def test_adopts_working_external_listeners_without_spawning(self) -> None:
        cfg = self._cfg()
        direct_url = f"http://127.0.0.1:{self.direct_port}"
        ready = {cfg.tor_socks_url, cfg.usque_exits[0], direct_url}
        sup, spawner = self._supervisor(cfg, probe=lambda url: url in ready)
        state = sup.tick()
        self.assertEqual(state["urls"], [cfg.tor_socks_url, direct_url, cfg.usque_exits[0]])
        self.assertEqual(spawner.calls, [])
        for key in ("tor", "usque_direct", "usque_chain"):
            method = state["methods"][key]
            self.assertTrue(method["up"], key)
            self.assertTrue(method["adopted"], key)
            self.assertFalse(method["managed"], key)
        self.assertEqual(es.managed_exit_urls(), state["urls"])
        # Engine merges the managed URLs with auto_egress on.
        engine_cfg = IiiConfig(
            enabled=True, exits=[], include_warp=False, include_tor=False, include_usque=False,
        )
        self.assertEqual(effective_exits(engine_cfg), state["urls"])

    def test_spawns_tor_and_usque_when_missing_then_publishes_when_ready(self) -> None:
        _write_direct_config(self.home)
        cfg = self._cfg()
        direct_url = f"http://127.0.0.1:{self.direct_port}"
        chain_url = cfg.usque_exits[0]
        ready: set[str] = set()
        spawner = _Spawner()

        def on_spawn(proc, argv):
            if "tor" in Path(argv[0]).name:
                ready.add(cfg.tor_socks_url)
            elif "usque" in Path(argv[0]).name:
                if "-P" in argv:
                    ready.add(chain_url)
                else:
                    ready.add(direct_url)

        spawner.on_spawn = on_spawn
        sup, _ = self._supervisor(cfg, spawner=spawner, probe=lambda url: url in ready)

        first = sup.tick()
        self.assertEqual(first["urls"], [])
        self.assertEqual(len(spawner.calls), 3)
        tor_call = next(c for c in spawner.calls if "tor" in Path(c[0][0]).name)
        self.assertIn(f"127.0.0.1:{self.tor_port}", tor_call[0])
        self.assertIn(f"127.0.0.1:{self.ctrl_port}", tor_call[0])
        self.assertIn("--CookieAuthentication", tor_call[0])
        self.assertTrue(tor_call[0][tor_call[0].index("--CookieAuthentication") + 1] == "0")
        direct_call = next(
            c for c in spawner.calls if "usque" in Path(c[0][0]).name and "-P" not in c[0]
        )
        self.assertIn("--http2", direct_call[0])
        self.assertEqual(direct_call[0][direct_call[0].index("-p") + 1], str(self.direct_port))
        chain_call = next(
            c for c in spawner.calls if "usque" in Path(c[0][0]).name and "-P" in c[0]
        )
        forwarder_port = chain_call[0][chain_call[0].index("-P") + 1]
        self.assertTrue(0 < int(forwarder_port) < 65536)
        self.assertEqual(chain_call[0][chain_call[0].index("-p") + 1], str(self.chain_port))
        chain_cfg = json.loads((self.home / "egress" / "usque-chain.json").read_text(encoding="utf-8"))
        self.assertEqual(chain_cfg["endpoint_h2_v4"], "127.0.0.1")
        self.assertEqual(chain_cfg["endpoint_v4"], "162.159.198.2")
        self.assertEqual(chain_cfg["private_key"], "test-private-key")
        # Forwarder really bound the port handed to the chained usque process.
        self.assertEqual(sup._forwarder.port, int(forwarder_port))

        second = sup.tick()
        self.assertEqual(second["urls"], [cfg.tor_socks_url, direct_url, chain_url])
        self.assertEqual(len(spawner.calls), 3)
        for key in ("tor", "usque_direct", "usque_chain"):
            self.assertTrue(second["methods"][key]["up"], key)
            self.assertTrue(second["methods"][key]["managed"], key)
            self.assertFalse(second["methods"][key]["adopted"], key)
        self.assertEqual(es.managed_exit_urls(), [cfg.tor_socks_url, direct_url, chain_url])
        self.assertTrue(any(Path(c[1]).exists() or c[1].suffix == ".log" for c in spawner.calls))

    def test_registers_usque_config_when_missing_and_backs_off_on_failure(self) -> None:
        cfg = self._cfg()
        calls: list[list[str]] = []
        fail = {"on": False}

        def run_cmd(argv, timeout):
            calls.append(list(argv))
            if fail["on"]:
                return 1, "429 rate limited"
            path = Path(argv[argv.index("-c") + 1])
            _write_direct_config(self.home)
            return 0, "registered"

        spawner = _Spawner()
        spawner.on_spawn = lambda proc, argv: None
        sup = es.EgressSupervisor(
            load_config=lambda: cfg, home=self.home, probe=lambda url: False,
            spawn=spawner, run_command=run_cmd,
            tools={"tor": r"C:\fake\tor.exe", "usque": r"C:\fake\usque.exe"},
            forwarder_port=0, direct_port=self.direct_port, unready_grace_s=0.0,
        )
        self.addCleanup(sup.stop)
        state = sup.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], [r"C:\fake\usque.exe", "register"])
        self.assertIn("-a", calls[0])
        chain_cfg = json.loads((self.home / "egress" / "usque-chain.json").read_text(encoding="utf-8"))
        self.assertEqual(chain_cfg["endpoint_h2_v4"], "127.0.0.1")
        usque_spawns = [c for c in spawner.calls if "usque" in Path(c[0][0]).name]
        self.assertEqual(len(usque_spawns), 2)
        self.assertFalse(state["methods"]["usque_direct"]["up"])
        # Second tick reuses the registered config (no new register call).
        sup.tick()
        self.assertEqual(len(calls), 1)

        # A fresh home with failing registration backs off instead of retrying every tick.
        shutil.rmtree(self.home / "egress", ignore_errors=True)
        fail["on"] = True
        calls.clear()
        sup._slots.clear()
        sup.tick()
        sup.tick()
        self.assertEqual(len(calls), 1)
        self.assertIn("no usque config", sup._last_state["methods"]["usque_direct"]["detail"])

    def test_warp_launches_topup_when_slots_missing_and_stops_when_full(self) -> None:
        wdir = self.home / "warp"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "topup.ps1").write_text("# dummy topup\n", encoding="utf-8")
        p1, p2 = _free_port(), _free_port()
        ready: set[str] = set()
        cfg = self._cfg(include_warp=True)
        direct_url = f"http://127.0.0.1:{self.direct_port}"
        ready.update({cfg.tor_socks_url, cfg.usque_exits[0], direct_url})
        spawner = _Spawner()
        sup, _ = self._supervisor(
            cfg, spawner=spawner, probe=lambda url: url in ready,
            expected_warp_slots=2, forwarder_port=0,
        )
        state = sup.tick()
        self.assertEqual(len(spawner.calls), 1)
        argv = spawner.calls[0][0]
        self.assertTrue(Path(argv[0]).name.lower().startswith("powershell"))
        self.assertIn(str(wdir / "topup.ps1"), argv)
        warp = state["methods"]["warp"]
        self.assertFalse(warp["up"])
        self.assertTrue(warp["topup_running"])
        self.assertEqual(warp["alive"], 0)
        self.assertEqual(warp["expected"], 2)

        # topup did its job: both slots live, process exited, no new spawn.
        (wdir / "proxy-1.conf").write_text(
            "[Socks5]\nBindAddress = 127.0.0.1:%d\n" % p1, encoding="utf-8",
        )
        (wdir / "proxy-2.conf").write_text(
            "[Socks5]\nBindAddress = 0.0.0.0:%d\n" % p2, encoding="utf-8",
        )
        ready.update({f"socks5://127.0.0.1:{p1}", f"socks5://127.0.0.1:{p2}"})
        spawner.procs[0].returncode = 0
        state = sup.tick()
        self.assertEqual(len(spawner.calls), 1)
        warp = state["methods"]["warp"]
        self.assertTrue(warp["up"])
        self.assertEqual(warp["alive"], 2)
        self.assertFalse(warp["topup_running"])
        self.assertEqual(
            [slot["url"] for slot in warp["slots"]],
            [f"socks5://127.0.0.1:{p1}", f"socks5://127.0.0.1:{p2}"],
        )

    def test_heals_protocol_dead_warp_slot_via_rotate(self) -> None:
        wdir = self.home / "warp"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "topup.ps1").write_text("# dummy topup\n", encoding="utf-8")
        (wdir / "rotate.ps1").write_text("# dummy rotate\n", encoding="utf-8")
        dead_port = _free_port()
        (wdir / "proxy-1.conf").write_text(
            "[Socks5]\nBindAddress = 127.0.0.1:%d\n" % dead_port, encoding="utf-8",
        )
        cfg = self._cfg(include_warp=True)
        cfg.rotate_on_limit = True
        direct_url = f"http://127.0.0.1:{self.direct_port}"
        ready = {cfg.tor_socks_url, cfg.usque_exits[0], direct_url}
        spawner = _Spawner()
        sup, _ = self._supervisor(
            cfg, spawner=spawner, probe=lambda url: url in ready,
            expected_warp_slots=1, forwarder_port=0,
            warp_dead_grace_s=0.0, warp_rotate_cooldown_s=600.0,
        )
        state = sup.tick()
        self.assertEqual(len(spawner.calls), 1)
        argv = spawner.calls[0][0]
        self.assertIn(str(wdir / "rotate.ps1"), argv)
        self.assertEqual(argv[-1], str(dead_port))
        warp = state["methods"]["warp"]
        self.assertFalse(warp["up"])
        self.assertTrue(warp["rotate_running"])
        self.assertIn("rotate slot 1", warp["detail"])
        # While the healer runs (and during its cooldown) topup is not spawned.
        state = sup.tick()
        self.assertEqual(len(spawner.calls), 1)
        self.assertEqual(state["methods"]["warp"]["detail"], "rotate running")
        # Slot recovers: no further spawns, dead tracking cleared.
        spawner.procs[0].returncode = 0
        ready.add(f"socks5://127.0.0.1:{dead_port}")
        state = sup.tick()
        self.assertTrue(state["methods"]["warp"]["up"])
        self.assertEqual(len(spawner.calls), 1)

    def test_moves_to_alternate_port_when_preferred_listener_is_unusable(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", self.tor_port))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        cfg = self._cfg()
        ready: set[str] = set()
        spawner = _Spawner()

        def on_spawn(proc, argv):
            sock_port = argv[argv.index("--SocksPort") + 1].split(":")[-1]
            ready.add(f"socks5h://127.0.0.1:{sock_port}")

        spawner.on_spawn = on_spawn
        # usque listeners are externally ready; only Tor needs spawning.
        base_ready = {cfg.usque_exits[0], f"http://127.0.0.1:{self.direct_port}"}
        sup, _ = self._supervisor(
            cfg, spawner=spawner, probe=lambda url: url in ready or url in base_ready,
            unready_grace_s=0.0,
        )
        state = sup.tick()
        tor_method = state["methods"]["tor"]
        self.assertFalse(tor_method["up"])
        moved_port = tor_method["port"]
        self.assertNotEqual(moved_port, self.tor_port)
        # Tick until Tor spawns (tolerates an ephemeral-port collision in the
        # full suite forcing one extra port move).
        tor_calls = []
        for _ in range(6):
            state = sup.tick()
            tor_calls = [c for c in spawner.calls if "tor" in Path(c[0][0]).name]
            if tor_calls:
                moved_port = state["methods"]["tor"]["port"]
                break
        self.assertEqual(len(tor_calls), 1)
        argv = tor_calls[0][0]
        self.assertEqual(argv[argv.index("--SocksPort") + 1], f"127.0.0.1:{moved_port}")
        alt_control = argv[argv.index("--ControlPort") + 1]
        self.assertNotEqual(alt_control, f"127.0.0.1:{self.ctrl_port}")
        state = sup.tick()
        self.assertTrue(state["methods"]["tor"]["up"])
        self.assertEqual(state["methods"]["tor"]["url"], f"socks5h://127.0.0.1:{moved_port}")
        self.assertTrue(state["methods"]["tor"]["managed"])
        self.assertIn(f"socks5h://127.0.0.1:{moved_port}", state["urls"])

    def test_adopts_surviving_usque_listener_on_nearby_port(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", self.direct_port))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        _write_direct_config(self.home)
        cfg = self._cfg()
        orphan_url = f"http://127.0.0.1:{self.direct_port + 10}"
        ready = {cfg.tor_socks_url, cfg.usque_exits[0], orphan_url}
        sup, spawner = self._supervisor(
            cfg, probe=lambda url: url in ready, unready_grace_s=0.0,
        )
        state = sup.tick()
        method = state["methods"]["usque_direct"]
        self.assertTrue(method["up"])
        self.assertTrue(method["adopted"])
        self.assertEqual(method["url"], orphan_url)
        self.assertEqual(method["port"], self.direct_port + 10)
        usque_spawns = [c for c in spawner.calls if "usque" in Path(c[0][0]).name]
        self.assertEqual(usque_spawns, [])
        self.assertIn(orphan_url, state["urls"])

    def test_single_instance_lock_and_lock_release(self) -> None:
        lock_a = es._FileLock(self.home / "egress" / "test.lock")
        lock_b = es._FileLock(self.home / "egress" / "test.lock")
        self.assertTrue(lock_a.acquire())
        self.assertTrue(lock_a.held)
        self.assertFalse(lock_b.acquire())
        lock_a.release()
        self.assertFalse(lock_a.held)
        self.assertTrue(lock_b.acquire())
        lock_b.release()

        cfg = self._cfg(auto_egress=False)
        first = es.EgressSupervisor(load_config=lambda: cfg, home=self.home, interval=0.5)
        second = es.EgressSupervisor(load_config=lambda: cfg, home=self.home, interval=0.5)
        third = es.EgressSupervisor(load_config=lambda: cfg, home=self.home, interval=0.5)
        self.assertTrue(first.start())
        self.assertTrue(first._lock_file.held)
        self.assertFalse(second.start())
        second.stop()
        self.assertTrue(first._thread is not None and first._thread.is_alive())
        first.stop()
        self.assertFalse(first._lock_file.held)
        self.assertTrue(third.start())
        third.stop()

    def test_standby_supervisor_takes_over_when_owner_stops(self) -> None:
        cfg = self._cfg(auto_egress=False)
        first = es.EgressSupervisor(load_config=lambda: cfg, home=self.home, interval=0.2)
        standby = es.EgressSupervisor(load_config=lambda: cfg, home=self.home, interval=0.2)
        self.addCleanup(standby.stop)
        self.assertTrue(first.start())
        self.assertFalse(standby.start())
        self.assertFalse(standby._lock_file.held)
        first.stop()
        deadline = time.time() + 5.0
        while time.time() < deadline and not standby._lock_file.held:
            time.sleep(0.05)
        self.assertTrue(standby._lock_file.held)
        standby.stop()
        self.assertFalse(standby._lock_file.held)


if __name__ == "__main__":
    unittest.main()
