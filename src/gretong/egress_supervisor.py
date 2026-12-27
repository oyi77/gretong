"""Zero-config local egress supervisor (standard library only).

The gateway and relay entry points start one supervisor per ``GRETONG_HOME``
(exclusive file lock).  It keeps the local egress methods used by the
``direct`` III transport alive without manual steps:

* Tor SOCKS5 + control port: adopts an already working local Tor listener
  (for example one started by the desktop app) or launches ``tor.exe`` with
  its own data directory and empty control-port auth so ``SIGNAL NEWNYM``
  rotation works.
* usque (Cloudflare WARP MASQUE): registers a WARP device config when the
  saved config is missing, runs a direct HTTP/2 proxy listener and a
  pre-chained listener whose ``endpoint_h2_v4`` points at a local TCP
  forwarder.  That forwarder dials the Cloudflare MASQUE edge through a
  local upstream proxy (Psiphon HTTP proxy first, WARP SOCKS5 slots as
  fallback), giving a real double-layer exit without external helpers.
* WARP WireGuard slots: launches ``warp/topup.ps1`` when ``proxy-*.conf``
  slots are missing or dead (the script provisions/registers devices and
  starts ``wireproxy``).

The resulting usable exits are published atomically in
``$GRETONG_HOME/egress/state.json`` and picked up by the III engine via
``auto_egress`` (default on, direct transport only).  Child daemons are
detached and deliberately survive a gateway/relay restart; the supervisor
adopts them again on the next start.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .paths import home_dir

STATE_VERSION = 1
DEFAULT_TOR_SOCKS = "socks5h://127.0.0.1:9150"
DEFAULT_TOR_CONTROL = "127.0.0.1:9151"
DEFAULT_USQUE_DIRECT_PORT = 41000
DEFAULT_USQUE_CHAIN_PORT = 55102
DEFAULT_FORWARDER_PORT = 41980
DEFAULT_WARP_SLOTS = 4
DEFAULT_PROBE_TARGET = ("opencode.ai", 443)
CHAIN_EDGE_FALLBACK = ("162.159.198.2", 443)
POLL_INTERVAL_S = 5.0
LOCAL_PROBE_TIMEOUT_S = 1.0

_READY_HTTP_RE = re.compile(rb"HTTP/\d(?:\.\d)?\s+200\b")
_BIND_RE = re.compile(r"^\s*BindAddress\s*=\s*(\S+)\s*$", re.IGNORECASE)
_SLOT_RE = re.compile(r"^proxy-(\d+)\.conf$")


# --------------------------------------------------------------- small utils
def _normalize_proxy(value: Any) -> str:
    text = str(value or "").strip().strip("\"'")
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    return text.rstrip("/")


def split_proxy(value: Any) -> tuple[str, int, str]:
    """Return ``(host, port, scheme)`` for a proxy URL or bare host:port."""
    text = _normalize_proxy(value)
    if not text:
        return "", 0, ""
    try:
        parts = urlsplit(text)
        scheme = (parts.scheme or "http").lower()
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "", 0, ""
    if port is None:
        port = 443 if scheme == "https" else (1080 if scheme.startswith("socks") else 80)
    return host, int(port), scheme


def _socks_url(host: str, port: int, scheme: str = "socks5h") -> str:
    host = host or "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{host}:{int(port)}"


def tcp_open(host: str, port: int, timeout: float = 0.3) -> bool:
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def local_exit_ready(
    url: str,
    timeout: float = LOCAL_PROBE_TIMEOUT_S,
    target: tuple[str, int] = DEFAULT_PROBE_TARGET,
) -> bool:
    """Protocol probe for a local SOCKS5 or HTTP proxy listener.

    SOCKS candidates must answer the SOCKS5 no-auth greeting; HTTP proxies
    must complete a ``CONNECT`` to the probe target with a 2xx status.  A bare
    open TCP port is not enough: a dead usque tunnel still accepts TCP before
    failing or stalling on ``CONNECT``.
    """
    host, port, scheme = split_proxy(url)
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=min(timeout, 0.5)) as sock:
            sock.settimeout(timeout)
            if scheme.startswith("socks"):
                sock.sendall(b"\x05\x01\x00")
                reply = sock.recv(2)
                return reply == b"\x05\x00"
            t_host, t_port = target
            request = (
                f"CONNECT {t_host}:{int(t_port)} HTTP/1.1\r\n"
                f"Host: {t_host}:{int(t_port)}\r\n"
                "Proxy-Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
            sock.sendall(request)
            line = b""
            while b"\n" not in line and len(line) < 256:
                chunk = sock.recv(256 - len(line))
                if not chunk:
                    break
                line += chunk
            return bool(_READY_HTTP_RE.match(line))
    except OSError:
        return False


def _port_bindable(host: str, port: int) -> bool:
    if not host or port <= 0:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _pick_free_port(host: str, preferred: int, avoid: set[int] | None = None) -> int:
    """Prefer ``preferred``; otherwise scan ``preferred+10..`` then ephemeral."""
    avoid = avoid or set()
    host = host or "127.0.0.1"
    candidates = [int(preferred)] if preferred and preferred not in avoid else []
    for offset in range(10, 200, 10):
        if preferred > 0 and preferred + offset < 65535:
            candidates.append(preferred + offset)
    for cand in candidates:
        if cand in avoid or tcp_open(host, cand, 0.15):
            continue
        if _port_bindable(host, cand):
            return cand
    for _ in range(20):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, 0))
            port = int(sock.getsockname()[1])
        except OSError:
            port = 0
        finally:
            sock.close()
        if port and port not in avoid:
            return port
    return 0


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".egress-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- public state
def egress_dir(home: str | os.PathLike[str] | None = None) -> Path:
    return (Path(home) if home else home_dir()) / "egress"


def state_path(home: str | os.PathLike[str] | None = None) -> Path:
    return egress_dir(home) / "state.json"


def managed_state(home: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Return the supervisor's last published state (empty dict if none)."""
    data = _read_json(state_path(home))
    return data if isinstance(data, dict) else {}


def managed_exit_urls(home: str | os.PathLike[str] | None = None) -> list[str]:
    """Currently usable local exits published by the egress supervisor."""
    data = managed_state(home)
    raw = data.get("urls")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        url = _normalize_proxy(item)
        if url and url not in out:
            out.append(url)
    return out


def managed_method(name: str) -> dict[str, Any]:
    methods = managed_state().get("methods")
    if isinstance(methods, dict):
        item = methods.get(name)
        if isinstance(item, dict):
            return item
    return {}


# ------------------------------------------------------------------ tool paths
def _candidate_tool_paths(name: str) -> list[Path]:
    exe = name + (".exe" if os.name == "nt" else "")
    out: list[Path] = []
    # ``LOCALAPPDATA`` belongs to the process owner.  Under LocalSystem (the
    # NSSM relay service) it points at the system profile, so also check the
    # desktop profile that owns ``GRETONG_HOME`` (same pattern as
    # ``curl_impersonate_path`` in iii.py).
    local_bases: list[str] = []
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        local_bases.append(local)
    owner_local = str(home_dir().parent / "AppData" / "Local")
    if owner_local not in local_bases:
        local_bases.append(owner_local)
    user_profile = (os.environ.get("USERPROFILE") or "").strip()
    if user_profile:
        candidate = str(Path(user_profile) / "AppData" / "Local")
        if candidate not in local_bases:
            local_bases.append(candidate)
    for base in local_bases:
        deps = Path(base) / "Programs" / "ai.opencode.desktop" / "deps"
        out.append(deps / name / exe)
        out.append(deps / exe)
    home = home_dir()
    out.extend([
        home / "bin" / exe,
        egress_dir() / "bin" / exe,
    ])
    found = shutil.which(name) or shutil.which(exe)
    if found:
        out.append(Path(found))
    return out


def find_tool(name: str) -> Path | None:
    for candidate in _candidate_tool_paths(name):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _powershell_exe() -> str:
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    full = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    try:
        if full.is_file():
            return str(full)
    except OSError:
        pass
    return "powershell.exe"


# ------------------------------------------------------------------- commands
def tor_argv(
    tor_exe: str | os.PathLike[str],
    socks_port: int,
    control_port: int,
    data_dir: str | os.PathLike[str],
    log_path: str | os.PathLike[str],
) -> list[str]:
    return [
        str(tor_exe),
        "--SocksPort", f"127.0.0.1:{int(socks_port)}",
        "--ControlPort", f"127.0.0.1:{int(control_port)}",
        "--DataDirectory", str(data_dir),
        "--CookieAuthentication", "0",
        "--Log", f"notice file {log_path}",
    ]


def usque_register_argv(
    usque_exe: str | os.PathLike[str], config_path: str | os.PathLike[str], name: str,
) -> list[str]:
    return [str(usque_exe), "register", "-c", str(config_path), "-a", "-n", name]


def usque_proxy_argv(
    usque_exe: str | os.PathLike[str],
    config_path: str | os.PathLike[str],
    port: int,
    *,
    http2: bool = True,
    connect_port: int | None = None,
) -> list[str]:
    argv = [str(usque_exe), "-c", str(config_path), "http-proxy"]
    if http2:
        argv.append("--http2")
    argv.extend(["--always-reconnect", "-b", "127.0.0.1", "-p", str(int(port))])
    if connect_port:
        argv.extend(["-P", str(int(connect_port))])
    return argv


def chain_config_payload(direct: dict[str, Any]) -> dict[str, Any]:
    """Copy a registered usque config and point HTTP/2 at the local chain."""
    payload = dict(direct)
    payload["endpoint_h2_v4"] = "127.0.0.1"
    payload["endpoint_h2_v6"] = ""
    return payload


def valid_usque_config(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and bool(str(data.get("private_key") or "").strip())
        and bool(str(data.get("endpoint_v4") or "").strip())
    )


def chain_edge_target(direct: dict[str, Any]) -> tuple[str, int]:
    raw = str(direct.get("endpoint_v4") or "").strip()
    host, port = raw, 443
    if raw.count(":") == 1:
        maybe_host, maybe_port = raw.rsplit(":", 1)
        if maybe_port.isdigit():
            host, port = maybe_host, int(maybe_port)
    if not host:
        return CHAIN_EDGE_FALLBACK
    return host, port


# -------------------------------------------------------------- WARP helpers
def warp_slot_urls(warp_directory: str | os.PathLike[str]) -> dict[int, str]:
    """Parse ``proxy-N.conf`` files into ``{slot: socks5://host:port}``."""
    out: dict[int, str] = {}
    wdir = Path(warp_directory)
    if not wdir.is_dir():
        return out
    for conf in sorted(wdir.glob("proxy-*.conf")):
        match = _SLOT_RE.match(conf.name)
        if not match:
            continue
        try:
            text = conf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        in_socks = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                in_socks = stripped.lower() in ("[socks5]", "[socks]")
                continue
            if not in_socks:
                continue
            bind = _BIND_RE.match(line)
            if not bind:
                continue
            hostport = bind.group(1)
            if hostport.startswith("0.0.0.0:"):
                hostport = "127.0.0.1:" + hostport.rsplit(":", 1)[1]
            out[int(match.group(1))] = "socks5://" + hostport
            break
    return out


def _ensure_warp_scripts(warp_directory: Path) -> None:
    """Copy bundled WARP scripts into ``$GRETONG_HOME/warp`` when missing."""
    source = Path(__file__).resolve().parents[2] / "scripts" / "warp"
    if not source.is_dir():
        return
    try:
        warp_directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for name in ("warp-common.ps1", "rotate.ps1", "topup.ps1", "up.ps1"):
        src = source / name
        dst = warp_directory / name
        if not src.is_file():
            continue
        try:
            if not dst.exists():
                shutil.copyfile(src, dst)
        except OSError:
            pass


# -------------------------------------------------------------- process spawn
def _spawn_detached(
    argv: list[str], log_path: Path, env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out = open(log_path, "ab")
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": out,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
        "env": env,
    }
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen([str(a) for a in argv], **kwargs)
    finally:
        out.close()


def _run_cmd(argv: list[str], timeout: float = 60.0) -> tuple[int, str]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run([str(a) for a in argv], **kwargs)
        return int(proc.returncode or 0), (proc.stdout or b"").decode("utf-8", "replace")[-600:]
    except Exception as exc:
        return 1, f"{type(exc).__name__}: {exc}"


class _FileLock:
    """Non-blocking exclusive inter-process lock released on process exit."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any = None

    def acquire(self) -> bool:
        if self._fh is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
        except OSError:
            return False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass

    @property
    def held(self) -> bool:
        return self._fh is not None


# ------------------------------------------------------------ tunnel handshakes
def _recv_exact(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise OSError("connection closed during handshake")
        data += chunk
    return data


def _open_http_tunnel(sock: socket.socket, target: tuple[str, int]) -> bytes:
    host, port = target
    request = (
        f"CONNECT {host}:{int(port)} HTTP/1.1\r\n"
        f"Host: {host}:{int(port)}\r\n"
        "Proxy-Connection: keep-alive\r\n\r\n"
    ).encode("ascii")
    sock.sendall(request)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 8192:
        chunk = sock.recv(1024)
        if not chunk:
            break
        data += chunk
    head, sep, leftover = data.partition(b"\r\n\r\n")
    if not sep:
        raise OSError("upstream proxy closed before CONNECT reply")
    first = head.split(b"\r\n", 1)[0]
    if not _READY_HTTP_RE.match(first):
        raise OSError("upstream proxy refused CONNECT: " + first.decode("latin-1", "replace")[:80])
    return leftover


def _open_socks_tunnel(sock: socket.socket, target: tuple[str, int]) -> bytes:
    host, port = target
    sock.sendall(b"\x05\x01\x00")
    if _recv_exact(sock, 2) != b"\x05\x00":
        raise OSError("upstream SOCKS5 proxy rejected no-auth greeting")
    host_bytes = host.encode("idna") if host else b""
    if len(host_bytes) > 255:
        raise OSError("target hostname too long for SOCKS5")
    request = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack("!H", int(port))
    sock.sendall(request)
    head = _recv_exact(sock, 4)
    if head[0] != 5 or head[1] != 0:
        raise OSError(f"upstream SOCKS5 CONNECT failed (code {head[1]})")
    atyp = head[3]
    if atyp == 1:
        _recv_exact(sock, 4)
    elif atyp == 4:
        _recv_exact(sock, 16)
    elif atyp == 3:
        length = _recv_exact(sock, 1)[0]
        _recv_exact(sock, length)
    else:
        raise OSError("upstream SOCKS5 proxy returned an unknown address type")
    _recv_exact(sock, 2)
    return b""


class ConnectForwarder:
    """Local TCP forwarder tunnelling one fixed target through upstream proxies.

    Used as the first hop of the pre-chained usque listener: usque dials
    ``127.0.0.1:<forwarder_port>`` for its MASQUE HTTP/2 connection and this
    forwarder relays that connection through Psiphon (HTTP CONNECT) or a
    WARP SOCKS5 slot to the Cloudflare edge.
    """

    def __init__(
        self,
        candidates: Callable[[], list[str]],
        target: tuple[str, int],
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        connect_timeout: float = 5.0,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._candidates = candidates
        self.target = (str(target[0]), int(target[1]))
        self.host = host or "127.0.0.1"
        self.requested_port = int(port)
        self.port = 0
        self._connect_timeout = max(0.5, float(connect_timeout))
        self._log = log or (lambda _msg: None)
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_upstream = ""
        self._last_error_log = 0.0

    def start(self) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.requested_port))
        sock.listen(64)
        sock.settimeout(0.5)
        self._sock = sock
        self.port = int(sock.getsockname()[1])
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, name="gretong-chain-fwd", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)

    @property
    def running(self) -> bool:
        return self._sock is not None and self._thread is not None and self._thread.is_alive()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                client, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _ordered_candidates(self) -> list[str]:
        raw = list(self._candidates() or [])
        out: list[str] = []
        if self._last_upstream and self._last_upstream in raw:
            out.append(self._last_upstream)
        for item in raw:
            url = _normalize_proxy(item)
            if url and url not in out:
                out.append(url)
        return out

    def _open_tunnel(self, proxy: str) -> tuple[socket.socket, bytes]:
        host, port, scheme = split_proxy(proxy)
        if not host or port <= 0:
            raise OSError("invalid upstream proxy URL")
        sock = socket.create_connection((host, port), timeout=self._connect_timeout)
        try:
            sock.settimeout(max(1.0, self._connect_timeout))
            if scheme.startswith("socks"):
                leftover = _open_socks_tunnel(sock, self.target)
            else:
                leftover = _open_http_tunnel(sock, self.target)
            sock.settimeout(None)
            return sock, leftover
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        leftover = b""
        error = ""
        for proxy in self._ordered_candidates():
            try:
                upstream, leftover = self._open_tunnel(proxy)
                self._last_upstream = proxy
                break
            except OSError as exc:
                error = str(exc)
                upstream = None
        if upstream is None:
            now = time.time()
            if now - self._last_error_log > 15.0:
                self._last_error_log = now
                self._log(f"chain forwarder: no usable upstream ({error[:160]})")
            try:
                client.close()
            except OSError:
                pass
            return
        try:
            if leftover:
                client.sendall(leftover)
            worker = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
            worker.start()
            self._pipe(upstream, client)
            worker.join(timeout=30.0)
        finally:
            for sock in (upstream, client):
                try:
                    sock.close()
                except OSError:
                    pass

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while not self._stop.is_set():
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


# ------------------------------------------------------------------ supervisor
@dataclass
class _Slot:
    proc: Any = None
    port: int = 0
    control_port: int = 0
    connect_port: int = 0
    started_at: float = 0.0
    failures: int = 0
    next_attempt_at: float = 0.0
    nonready_since: float = 0.0
    adopted: bool = False
    config_sig: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _default_config() -> Any:
    from .iii import IiiConfig

    return IiiConfig.load()


class EgressSupervisor:
    """Keeps local Tor/usque/WARP exits alive and publishes usable URLs."""

    def __init__(
        self,
        load_config: Callable[[], Any] | None = None,
        *,
        home: str | os.PathLike[str] | None = None,
        interval: float = POLL_INTERVAL_S,
        tools: dict[str, str | os.PathLike[str]] | None = None,
        probe: Callable[[str], bool] | None = None,
        spawn: Callable[[list[str], Path], Any] | None = None,
        run_command: Callable[[list[str], float], tuple[int, str]] | None = None,
        forwarder_port: int = DEFAULT_FORWARDER_PORT,
        direct_port: int = DEFAULT_USQUE_DIRECT_PORT,
        expected_warp_slots: int = DEFAULT_WARP_SLOTS,
        warp_dead_grace_s: float = 30.0,
        warp_rotate_cooldown_s: float = 120.0,
        warp_rotate_max_failures_s: float = 3600.0,
        unready_grace_s: float = 5.0,
    ) -> None:
        self._load_config = load_config or _default_config
        self._fixed_home = Path(home) if home else None
        self.interval = max(0.2, float(interval))
        self._tools = {str(k): Path(str(v)) for k, v in (tools or {}).items()}
        self._probe = probe or local_exit_ready
        self._spawn_fn = spawn or _spawn_detached
        self._run_command = run_command or _run_cmd
        self._forwarder_port = int(forwarder_port)
        self._direct_port = int(direct_port)
        self._expected_warp_slots = int(expected_warp_slots)
        self._warp_dead_grace_s = max(0.0, float(warp_dead_grace_s))
        self._warp_rotate_cooldown_s = max(0.0, float(warp_rotate_cooldown_s))
        self._warp_rotate_max_failures_s = max(0.0, float(warp_rotate_max_failures_s))
        self._unready_grace_s = max(0.0, float(unready_grace_s))
        self._lock_file = _FileLock(self._egress_dir() / "supervisor.lock")
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._tick_lock = threading.Lock()
        self._slots: dict[str, _Slot] = {}
        self._forwarder: ConnectForwarder | None = None
        self._forwarder_target: tuple[str, int] | None = None
        self._warp_proc: Any = None
        self._warp_started_at = 0.0
        self._warp_next_attempt = 0.0
        self._warp_failures = 0
        self._warp_dead_since: dict[int, float] = {}
        self._warp_rotate_next: dict[int, float] = {}
        self._warp_rotate_failures: dict[int, int] = {}
        self._warp_rotate_proc: Any = None
        self._warp_rotate_slot: int = 0
        self._register_failures = 0
        self._register_next_attempt = 0.0
        self._last_state: dict[str, Any] = {}

    # ------------------------------------------------------------- paths
    def _home(self) -> Path:
        return self._fixed_home if self._fixed_home is not None else home_dir()

    def _egress_dir(self) -> Path:
        return self._home() / "egress"

    def _state_path(self) -> Path:
        return self._egress_dir() / "state.json"

    def _log_path(self) -> Path:
        return self._egress_dir() / "supervisor.log"

    def _log(self, message: str) -> None:
        try:
            path = self._log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {message}\n")
        except OSError:
            pass

    def _slot(self, name: str) -> _Slot:
        slot = self._slots.get(name)
        if slot is None:
            slot = _Slot()
            self._slots[name] = slot
        return slot

    def _find_tool(self, name: str) -> Path | None:
        if name in self._tools:
            return self._tools[name]
        return find_tool(name)

    @staticmethod
    def _proc_alive(proc: Any) -> bool:
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:
            return False

    @staticmethod
    def _kill_proc(proc: Any) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass

    @staticmethod
    def _backoff(failures: int, base: float = 5.0, cap: float = 120.0) -> float:
        step = max(0, int(failures) - 1)
        return min(cap, base * (2 ** min(step, 5)))

    # ---------------------------------------------------------- lifecycle
    def start(self) -> bool:
        """Start supervising; ``True`` only when this process owns the lock.

        A second gateway/relay process still starts its thread in standby
        mode and takes over automatically when the owner exits (the file
        lock is released by the OS on process death).
        """
        if self._thread is not None and self._thread.is_alive():
            return self._lock_file.held
        owned = self._lock_file.acquire()
        try:
            self._egress_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if not owned:
            self._log("egress supervisor standby (another gretong process owns it)")
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="gretong-egress-supervisor", daemon=True
        )
        self._thread.start()
        return owned

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                if not self._lock_file.held:
                    if not self._lock_file.acquire():
                        self._stop.wait(self.interval)
                        continue
                    self._log("egress supervisor took over")
                try:
                    self.tick()
                except Exception as exc:  # keep supervising no matter what
                    self._log(f"tick error: {type(exc).__name__}: {exc}")
                self._stop.wait(self.interval)
        finally:
            self._stop_forwarder()

    def stop(self) -> None:
        """Stop supervising (detached children keep running)."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._stop_forwarder()
        self._lock_file.release()

    # ------------------------------------------------------------ tick
    def tick(self) -> dict[str, Any]:
        with self._tick_lock:
            cfg = self._load_config()
            now = time.time()
            if not bool(getattr(cfg, "auto_egress", True)):
                state = {
                    "version": STATE_VERSION,
                    "updated_at": now,
                    "pid": os.getpid(),
                    "auto": False,
                    "urls": [],
                    "methods": {},
                }
                self._write_state(state)
                return state
            self._ensure_base_dirs()
            methods: dict[str, Any] = {}
            urls: list[str] = []

            tor = self._ensure_tor(cfg, now)
            methods["tor"] = tor
            if tor.get("up") and tor.get("url"):
                urls.append(str(tor["url"]))

            direct = self._ensure_usque_direct(cfg, now)
            methods["usque_direct"] = direct
            if direct.get("up") and direct.get("url"):
                urls.append(str(direct["url"]))

            chain = self._ensure_usque_chain(cfg, now)
            methods["usque_chain"] = chain
            if chain.get("up") and chain.get("url"):
                urls.append(str(chain["url"]))

            warp = self._ensure_warp(cfg, now)
            methods["warp"] = warp

            state = {
                "version": STATE_VERSION,
                "updated_at": now,
                "pid": os.getpid(),
                "auto": True,
                "urls": urls,
                "methods": methods,
            }
            self._write_state(state)
            return state

    def _ensure_base_dirs(self) -> None:
        try:
            for path in (
                self._egress_dir(),
                self._egress_dir() / "logs",
                self._egress_dir() / "tor-data",
                home_dir() / "warp",
            ):
                path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def _write_state(self, state: dict[str, Any]) -> None:
        self._last_state = state
        try:
            _write_json(self._state_path(), state)
        except OSError as exc:
            self._log(f"state write failed: {exc}")

    # -------------------------------------------------------------- Tor
    def _ensure_tor(self, cfg: Any, now: float) -> dict[str, Any]:
        slot = self._slot("tor")
        cfg_socks = _normalize_proxy(getattr(cfg, "tor_socks_url", "") or DEFAULT_TOR_SOCKS)
        host, pref_port, scheme = split_proxy(cfg_socks)
        host = host or "127.0.0.1"
        pref_port = pref_port or 9150
        scheme = scheme if scheme in ("socks5", "socks5h", "socks") else "socks5h"
        cfg_control = str(getattr(cfg, "tor_control_url", "") or DEFAULT_TOR_CONTROL).strip()
        ctrl_host, pref_ctrl, _ = split_proxy(cfg_control)
        ctrl_host = ctrl_host or host
        pref_ctrl = pref_ctrl or 9151
        if slot.port <= 0:
            slot.port, slot.control_port = pref_port, pref_ctrl
            slot.extra["host"] = host
            slot.extra["ctrl_host"] = ctrl_host
        url = _socks_url(slot.extra.get("host", host), slot.port, scheme)
        control = f"{slot.extra.get('ctrl_host', ctrl_host)}:{slot.control_port}"
        alive = self._proc_alive(slot.proc)

        if self._probe(url):
            if not alive:
                slot.adopted = True
            slot.failures = 0
            slot.nonready_since = 0.0
            slot.extra["control_ok"] = tcp_open(slot.extra.get("ctrl_host", ctrl_host), slot.control_port, 0.3)
            return {
                "kind": "tor", "up": True, "url": url, "control": control,
                "managed": alive, "adopted": not alive, "port": slot.port,
                "pid": int(getattr(slot.proc, "pid", 0) or 0) if alive else 0,
                "control_port_open": bool(slot.extra.get("control_ok")),
            }

        if alive:
            age = now - slot.started_at
            if age < 25.0:
                return {"kind": "tor", "up": False, "url": url, "control": control,
                        "managed": True, "detail": "starting", "port": slot.port}
            self._kill_proc(slot.proc)
            slot.proc = None
            slot.failures += 1
            slot.next_attempt_at = now + self._backoff(slot.failures)
            self._log(f"tor listener did not become ready; restarting (attempt {slot.failures})")
            return {"kind": "tor", "up": False, "url": url, "control": control,
                    "managed": False, "detail": "restarting", "port": slot.port}

        host_for_bind = slot.extra.get("host", host)
        occupied = tcp_open(host_for_bind, slot.port, 0.2)
        if occupied:
            if slot.nonready_since <= 0.0:
                slot.nonready_since = now
            if now - slot.nonready_since < self._unready_grace_s:
                return {"kind": "tor", "up": False, "url": url, "control": control,
                        "managed": False, "detail": "waiting for listener", "port": slot.port}
            old_port = slot.port
            # Adopt a surviving Tor from a previous run on a nearby port pair.
            for offset in (10, 20, 30, 40, 50):
                cand = int(pref_port) + offset
                if cand == old_port or cand <= 0 or cand >= 65535:
                    continue
                cand_url = _socks_url(host_for_bind, cand, scheme)
                if self._probe(cand_url):
                    slot.port = cand
                    slot.control_port = int(pref_ctrl) + offset
                    slot.nonready_since = 0.0
                    slot.failures = 0
                    slot.extra["control_ok"] = tcp_open(
                        slot.extra.get("ctrl_host", ctrl_host), slot.control_port, 0.3
                    )
                    self._log(f"tor adopted surviving listener on {cand}")
                    return {
                        "kind": "tor", "up": True, "url": cand_url,
                        "control": f"{slot.extra.get('ctrl_host', ctrl_host)}:{slot.control_port}",
                        "managed": False, "adopted": True, "port": slot.port,
                        "pid": 0, "control_port_open": bool(slot.extra.get("control_ok")),
                    }
            alt_socks = _pick_free_port(host_for_bind, pref_port, avoid={old_port})
            alt_ctrl = _pick_free_port(slot.extra.get("ctrl_host", ctrl_host), pref_ctrl, avoid={slot.control_port, alt_socks})
            if alt_socks and alt_ctrl:
                slot.port, slot.control_port = alt_socks, alt_ctrl
                slot.nonready_since = 0.0
                self._log(f"tor port {old_port} unusable; switching to {alt_socks}/{alt_ctrl}")
            return {"kind": "tor", "up": False, "url": _socks_url(host_for_bind, slot.port, scheme),
                    "control": f"{slot.extra.get('ctrl_host', ctrl_host)}:{slot.control_port}",
                    "managed": False, "detail": "port occupied", "port": slot.port}

        slot.nonready_since = 0.0
        tool = self._find_tool("tor")
        if tool is None:
            return {"kind": "tor", "up": False, "url": url, "control": control,
                    "managed": False, "detail": "tor.exe not found", "port": slot.port}
        if now < slot.next_attempt_at:
            return {"kind": "tor", "up": False, "url": url, "control": control,
                    "managed": False, "detail": "backoff", "port": slot.port}
        data_dir = self._egress_dir() / "tor-data"
        log_file = self._egress_dir() / "logs" / "tor.log"
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            log_file.parent.mkdir(parents=True, exist_ok=True)
            argv = tor_argv(tool, slot.port, slot.control_port, data_dir, log_file)
            proc = self._spawn_fn(argv, log_file)
        except Exception as exc:
            slot.failures += 1
            slot.next_attempt_at = now + self._backoff(slot.failures)
            self._log(f"tor start failed: {type(exc).__name__}: {exc}")
            return {"kind": "tor", "up": False, "url": url, "control": control,
                    "managed": False, "detail": f"start failed: {exc}"[:160], "port": slot.port}
        slot.proc = proc
        slot.started_at = now
        slot.adopted = False
        slot.failures = 0
        self._log(f"tor started pid={getattr(proc, 'pid', 0)} socks={slot.port} control={slot.control_port}")
        return {"kind": "tor", "up": False, "url": url, "control": control,
                "managed": True, "detail": "starting", "port": slot.port}

    # ----------------------------------------------------------- usque config
    def _read_usque_config(self) -> dict[str, Any] | None:
        data = _read_json(self._egress_dir() / "usque-direct.json")
        return data if valid_usque_config(data) else None

    def _ensure_usque_config(self, now: float) -> dict[str, Any] | None:
        current = self._read_usque_config()
        if current is not None:
            return current
        if now < self._register_next_attempt:
            return None
        tool = self._find_tool("usque")
        if tool is None:
            return None
        path = self._egress_dir() / "usque-direct.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        argv = usque_register_argv(tool, path, "gretong-auto")
        code, output = self._run_command(argv, 60.0)
        data = self._read_usque_config()
        if code == 0 and data is not None:
            self._register_failures = 0
            self._register_next_attempt = 0.0
            self._log(f"usque device registered ({path.name})")
            return data
        self._register_failures += 1
        self._register_next_attempt = now + self._backoff(self._register_failures, base=30.0, cap=600.0)
        tail = " ".join(str(output or "").split())[-200:]
        self._log(f"usque register failed rc={code}: {tail}")
        return None

    def _write_chain_config(self, direct: dict[str, Any]) -> Path:
        chain_path = self._egress_dir() / "usque-chain.json"
        payload = chain_config_payload(direct)
        existing = _read_json(chain_path)
        if existing != payload:
            _write_json(chain_path, payload)
        return chain_path

    # ------------------------------------------------------- upstream list
    def _upstream_candidates(self, cfg: Any) -> list[str]:
        raw: list[str] = []
        for item in list(getattr(cfg, "exits", None) or []):
            url = _normalize_proxy(item)
            if url:
                raw.append(url)
        raw.extend(["http://127.0.0.1:8123", "http://127.0.0.1:8125"])
        if bool(getattr(cfg, "include_warp", True)):
            try:
                raw.extend(warp_slot_urls(home_dir() / "warp").values())
            except Exception:
                pass
        http_first: list[str] = []
        socks_after: list[str] = []
        seen: set[str] = set()
        for url in raw:
            if not url or url in seen:
                continue
            seen.add(url)
            scheme = split_proxy(url)[2]
            if scheme.startswith("socks"):
                socks_after.append(url)
            else:
                http_first.append(url)
        if self._forwarder is not None and self._forwarder._last_upstream in seen:
            ordered = [self._forwarder._last_upstream] + [u for u in http_first + socks_after if u != self._forwarder._last_upstream]
            return ordered
        return http_first + socks_after

    # -------------------------------------------------------------- forwarder
    def _stop_forwarder(self) -> None:
        fwd, self._forwarder = self._forwarder, None
        self._forwarder_target = None
        if fwd is not None:
            try:
                fwd.stop()
            except Exception:
                pass

    def _ensure_forwarder(self, cfg: Any, target: tuple[str, int]) -> ConnectForwarder | None:
        if self._forwarder is not None and self._forwarder.running and self._forwarder_target == target:
            return self._forwarder
        self._stop_forwarder()
        preferred = self._forwarder_port
        ports = [preferred] if preferred > 0 else [0]
        if preferred > 0:
            ports.extend([preferred + i for i in range(1, 12)])
        last_exc: Exception | None = None
        for port in ports:
            fwd = ConnectForwarder(
                lambda: self._upstream_candidates(cfg),
                target,
                port=port,
                log=self._log,
            )
            try:
                fwd.start()
            except OSError as exc:
                last_exc = exc
                continue
            self._forwarder = fwd
            self._forwarder_target = target
            self._log(f"chain forwarder listening on 127.0.0.1:{fwd.port} -> {target[0]}:{target[1]}")
            return fwd
        if last_exc is not None:
            self._log(f"chain forwarder bind failed: {last_exc}")
        return None

    # ------------------------------------------------------- usque listeners
    def _ensure_usque_listener(
        self,
        slot_name: str,
        slot: _Slot,
        *,
        host: str,
        preferred_port: int,
        prefer_offset_base: int,
        config_path: Path,
        http2: bool,
        connect_port: int | None,
        now: float,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if slot.port <= 0:
            slot.port = int(preferred_port)
        url = f"http://{host or '127.0.0.1'}:{int(slot.port)}"
        extra = extra or {}
        alive = self._proc_alive(slot.proc)

        def result(up: bool, **fields: Any) -> dict[str, Any]:
            data = {
                "kind": slot_name, "up": up, "url": url, "port": slot.port,
                "managed": alive and up, "adopted": bool((not alive) and up),
                "pid": int(getattr(slot.proc, "pid", 0) or 0) if alive else 0,
            }
            data.update(extra)
            data.update(fields)
            return data

        if self._probe(url):
            slot.failures = 0
            slot.nonready_since = 0.0
            slot.adopted = not alive
            return result(True, managed=alive, adopted=not alive)

        if alive:
            if connect_port is not None and int(slot.connect_port or 0) != int(connect_port):
                self._kill_proc(slot.proc)
                slot.proc = None
                slot.failures = 0
                slot.next_attempt_at = now + 0.5
                return result(False, detail="restarting for forwarder port")
            age = now - slot.started_at
            if age < 20.0:
                return result(False, detail="starting")
            self._kill_proc(slot.proc)
            slot.proc = None
            slot.failures += 1
            slot.next_attempt_at = now + self._backoff(slot.failures)
            self._log(f"{slot_name} tunnel not ready; restarting (attempt {slot.failures})")
            return result(False, detail="restarting")

        occupied = tcp_open(host, slot.port, 0.2)
        if occupied:
            if slot.nonready_since <= 0.0:
                slot.nonready_since = now
            if now - slot.nonready_since < self._unready_grace_s:
                return result(False, detail="waiting for listener")
            # Adopt a surviving listener from a previous run on a nearby port
            # (detached children outlive gateway restarts) instead of spawning
            # a fresh copy on yet another port.
            for offset in (10, 20, 30, 40, 50):
                cand = int(prefer_offset_base) + offset
                if cand == slot.port or cand <= 0 or cand >= 65535:
                    continue
                cand_url = f"http://{host or '127.0.0.1'}:{cand}"
                if self._probe(cand_url):
                    slot.port = cand
                    url = cand_url
                    slot.nonready_since = 0.0
                    slot.failures = 0
                    self._log(f"{slot_name} adopted surviving listener on {cand}")
                    return result(True, managed=False, adopted=True)
            alt = _pick_free_port(host, prefer_offset_base, avoid={slot.port})
            if alt and alt != slot.port:
                self._log(f"{slot_name} port {slot.port} unusable; switching to {alt}")
                slot.port = alt
                url = f"http://{host or '127.0.0.1'}:{int(slot.port)}"
                slot.nonready_since = 0.0
                return result(False, detail="moved to free port")
            return result(False, detail="port occupied")

        slot.nonready_since = 0.0
        tool = self._find_tool("usque")
        if tool is None:
            return result(False, detail="usque.exe not found")
        if not config_path.exists():
            return result(False, detail="usque config missing")
        if now < slot.next_attempt_at:
            return result(False, detail="backoff")
        log_file = self._egress_dir() / "logs" / f"{slot_name}.log"
        try:
            argv = usque_proxy_argv(
                tool, config_path, slot.port, http2=http2, connect_port=connect_port
            )
            proc = self._spawn_fn(argv, log_file)
        except Exception as exc:
            slot.failures += 1
            slot.next_attempt_at = now + self._backoff(slot.failures)
            self._log(f"{slot_name} start failed: {type(exc).__name__}: {exc}")
            return result(False, detail=f"start failed: {exc}"[:160])
        slot.proc = proc
        slot.started_at = now
        slot.connect_port = int(connect_port or 0)
        slot.adopted = False
        slot.failures = 0
        self._log(f"{slot_name} started pid={getattr(proc, 'pid', 0)} port={slot.port}")
        return result(False, detail="starting")

    def _ensure_usque_direct(self, cfg: Any, now: float) -> dict[str, Any]:
        slot = self._slot("usque_direct")
        if slot.port <= 0:
            slot.port = int(self._direct_port)
        url = f"http://127.0.0.1:{int(slot.port)}"
        alive = self._proc_alive(slot.proc)
        if self._probe(url):
            slot.failures = 0
            slot.nonready_since = 0.0
            return {
                "kind": "usque_direct", "up": True, "url": url, "port": slot.port,
                "managed": alive, "adopted": not alive,
                "pid": int(getattr(slot.proc, "pid", 0) or 0) if alive else 0,
            }
        direct = self._ensure_usque_config(now)
        if direct is None:
            return {
                "kind": "usque_direct", "up": False, "url": url,
                "port": slot.port, "managed": False,
                "adopted": False, "detail": "no usque config (registration pending or usque.exe missing)",
            }
        return self._ensure_usque_listener(
            "usque_direct", slot,
            host="127.0.0.1",
            preferred_port=self._direct_port,
            prefer_offset_base=self._direct_port,
            config_path=self._egress_dir() / "usque-direct.json",
            http2=True, connect_port=None, now=now,
        )

    def _ensure_usque_chain(self, cfg: Any, now: float) -> dict[str, Any]:
        slot = self._slot("usque_chain")
        exits = list(getattr(cfg, "usque_exits", None) or [])
        preferred_url = _normalize_proxy(exits[0]) if exits else f"http://127.0.0.1:{DEFAULT_USQUE_CHAIN_PORT}"
        host, pref_port, _ = split_proxy(preferred_url)
        host = "127.0.0.1" if host in ("", "localhost") else host
        prefer_port = pref_port or DEFAULT_USQUE_CHAIN_PORT
        if slot.port <= 0:
            slot.port = prefer_port
        url = f"http://{host}:{int(slot.port)}"
        alive = self._proc_alive(slot.proc)

        # An already working external chain (for example from the desktop
        # app) is adopted as-is; no forwarder is needed for it.
        if self._probe(url):
            slot.failures = 0
            slot.nonready_since = 0.0
            return {
                "kind": "usque_chain", "up": True, "url": url, "port": slot.port,
                "managed": alive, "adopted": not alive,
                "pid": int(getattr(slot.proc, "pid", 0) or 0) if alive else 0,
                "forwarder_port": self._forwarder.port if self._forwarder is not None and self._forwarder.running else 0,
                "layer": "pre-chained HTTP/2 (external)" if not alive else "double: Psiphon/WARP -> Cloudflare MASQUE (usque HTTP/2 chain)",
            }

        direct = self._ensure_usque_config(now)
        if direct is None:
            return {
                "kind": "usque_chain", "up": False, "url": url, "port": slot.port,
                "managed": False, "adopted": False,
                "detail": "no usque config (registration pending or usque.exe missing)",
            }
        try:
            chain_path = self._write_chain_config(direct)
        except OSError as exc:
            return {
                "kind": "usque_chain", "up": False, "url": url, "port": slot.port,
                "managed": False, "adopted": False, "detail": f"chain config write failed: {exc}",
            }
        target = chain_edge_target(direct)
        fwd = self._ensure_forwarder(cfg, target)
        if fwd is None:
            return {
                "kind": "usque_chain", "up": False, "url": url, "port": slot.port,
                "managed": False, "adopted": False, "detail": "chain forwarder unavailable",
            }
        return self._ensure_usque_listener(
            "usque_chain", slot,
            host=host,
            preferred_port=prefer_port,
            prefer_offset_base=prefer_port,
            config_path=chain_path,
            http2=True, connect_port=fwd.port, now=now,
            extra={
                "forwarder_port": fwd.port,
                "edge": f"{target[0]}:{target[1]}",
                "first_hop": fwd._last_upstream or "psiphon/warp (auto)",
                "layer": "double: Psiphon/WARP -> Cloudflare MASQUE (usque HTTP/2 chain)",
            },
        )

    # -------------------------------------------------------------- WARP
    def _ensure_warp(self, cfg: Any, now: float) -> dict[str, Any]:
        if not bool(getattr(cfg, "include_warp", True)):
            return {"kind": "warp", "up": False, "expected": self._expected_warp_slots,
                    "alive": 0, "slots": [], "detail": "include_warp is off"}
        wdir = self._home() / "warp"
        _ensure_warp_scripts(wdir)
        expected = max(1, int(self._expected_warp_slots))
        slot_urls = warp_slot_urls(wdir)
        slots: list[dict[str, Any]] = []
        alive = 0
        for number in range(1, expected + 1):
            url = slot_urls.get(number, "")
            up = bool(url) and self._probe(url)
            if up:
                alive += 1
                self._warp_dead_since.pop(number, None)
                self._warp_rotate_failures.pop(number, None)
            elif url:
                self._warp_dead_since.setdefault(number, now)
            else:
                self._warp_dead_since.pop(number, None)
            slots.append({"slot": number, "url": url, "up": up})
        warp_alive = self._proc_alive(self._warp_proc)
        rotate_alive = self._proc_alive(self._warp_rotate_proc)
        if self._warp_rotate_proc is not None and not rotate_alive:
            # The healer finished without reviving its slot: back off
            # exponentially (capped) instead of re-running rotate.ps1 every
            # cooldown window forever.
            failed_slot = self._warp_rotate_slot
            self._warp_rotate_proc = None
            self._warp_rotate_slot = 0
            if failed_slot:
                item = next((s for s in slots if int(s["slot"]) == failed_slot), None)
                if item is not None and not item["up"]:
                    failures = int(self._warp_rotate_failures.get(failed_slot, 0)) + 1
                    self._warp_rotate_failures[failed_slot] = failures
                    delay = min(
                        self._warp_rotate_max_failures_s,
                        max(self._warp_rotate_cooldown_s, 0.0) * (2 ** min(failures - 1, 5)),
                    ) if failures > 0 else self._warp_rotate_cooldown_s
                    self._warp_rotate_next[failed_slot] = now + max(0.0, float(delay))
                    self._log(
                        f"warp slot {failed_slot} rotate did not revive it "
                        f"(failure {failures}); next attempt in {delay:.0f}s"
                    )
                else:
                    self._warp_rotate_failures.pop(failed_slot, None)
        state: dict[str, Any] = {
            "kind": "warp", "up": alive >= expected, "expected": expected,
            "alive": alive, "slots": slots,
            "topup_running": bool(warp_alive),
            "topup_pid": int(getattr(self._warp_proc, "pid", 0) or 0) if warp_alive else 0,
            "rotate_running": bool(rotate_alive),
            "rotate_pid": int(getattr(self._warp_rotate_proc, "pid", 0) or 0) if rotate_alive else 0,
        }
        if alive >= expected:
            return state
        # A slot whose wireproxy still listens but whose tunnel is dead passes
        # topup's port/pid check yet fails the protocol probe forever.  Heal
        # it through rotate.ps1 (the same verified slot restart the engine
        # uses on 429), one slot at a time and with a cooldown.
        if rotate_alive:
            state["detail"] = "rotate running"
            return state
        state["rotate_running"] = bool(rotate_alive)
        if bool(getattr(cfg, "rotate_on_limit", True)) and not warp_alive:
            for item in slots:
                number = int(item["slot"])
                if not item["url"] or item["up"]:
                    continue
                if now - self._warp_dead_since.get(number, now) < self._warp_dead_grace_s:
                    continue
                if now < self._warp_rotate_next.get(number, 0.0):
                    continue
                script = wdir / "rotate.ps1"
                if not script.is_file():
                    continue
                _host, port, _scheme = split_proxy(item["url"])
                if port <= 0:
                    continue
                argv = [
                    _powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(script), str(port),
                ]
                log_file = self._egress_dir() / "logs" / f"warp-rotate-{number}.log"
                try:
                    proc = self._spawn_fn(argv, log_file)
                except Exception as exc:
                    self._warp_rotate_next[number] = now + self._warp_rotate_cooldown_s
                    self._log(f"warp slot {number} rotate start failed: {type(exc).__name__}: {exc}")
                    continue
                self._warp_rotate_proc = proc
                self._warp_rotate_slot = number
                self._warp_rotate_next[number] = now + self._warp_rotate_cooldown_s
                self._warp_dead_since.pop(number, None)
                self._log(f"warp slot {number} rotate started pid={getattr(proc, 'pid', 0)} port={port}")
                state["rotate_running"] = True
                state["rotate_pid"] = int(getattr(proc, "pid", 0) or 0)
                state["detail"] = f"rotate slot {number} started"
                return state
        topup = wdir / "topup.ps1"
        if not topup.is_file():
            state["detail"] = "topup.ps1 missing"
            return state
        if warp_alive:
            state["detail"] = "topup running"
            return state
        if self._warp_proc is not None:
            # Previous watcher exited while slots are still missing.
            self._kill_proc(self._warp_proc)
            self._warp_proc = None
            self._warp_failures += 1
            self._warp_next_attempt = max(
                self._warp_next_attempt, now + self._backoff(self._warp_failures, base=30.0, cap=600.0)
            )
        if now < self._warp_next_attempt:
            state["detail"] = "topup backoff"
            return state
        log_file = self._egress_dir() / "logs" / "warp-topup.log"
        argv = [
            _powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(topup),
        ]
        try:
            proc = self._spawn_fn(argv, log_file)
        except Exception as exc:
            self._warp_failures += 1
            self._warp_next_attempt = now + self._backoff(self._warp_failures, base=30.0, cap=600.0)
            self._log(f"warp topup start failed: {type(exc).__name__}: {exc}")
            state["detail"] = f"topup start failed: {exc}"[:160]
            return state
        self._warp_proc = proc
        self._warp_started_at = now
        self._warp_next_attempt = now + 30.0
        self._log(f"warp topup started pid={getattr(proc, 'pid', 0)} ({alive}/{expected} slots up)")
        state["topup_running"] = True
        state["topup_pid"] = int(getattr(proc, "pid", 0) or 0)
        state["detail"] = "topup started"
        return state


def start_supervisor(load_config: Callable[[], Any] | None = None, **kwargs: Any) -> EgressSupervisor:
    """Create and start a supervisor; returns it even if another owner holds the lock."""
    supervisor = EgressSupervisor(load_config=load_config, **kwargs)
    try:
        supervisor.start()
    except Exception:
        pass
    return supervisor
