"""Native III engine for free opencode.ai models.

By default requests are bridged statelessly over HTTPS to the upstream
OpenAI-compatible endpoint (``transport="direct"``): the caller's messages,
tools and generation options are forwarded verbatim, so remote machines get
inference with their own context only.  The legacy ``transport="cli"`` lane
still drives ``opencode-cli.exe`` (an agentic workspace runner rooted at
``cfg.work`` that injects local agent context and can call local tools) for
compatibility, but it is opt-in.

The old standalone relay (``C:\\opencode\\relay.py``) hard-coded 12 model
names and shelled out to ``opencode-cli.exe`` per request through two
Psiphon exits.  This module keeps the working mechanism but rebuilds it as a
proper, async, self-contained part of gretong:

* **Dynamic model catalog** — ``store/iii-models.json`` is refreshed from
  ``https://opencode.ai/inference/openai/v1/models`` (free chat models with
  zero text price) and intersected with the models the installed CLI actually
  advertises (``opencode-cli.exe --standalone models``).  Nothing is pinned
  except as an offline fallback.
* **Exit routing** — direct first, then a round-robin over the configured
  psiphon exits, with per-route cooldowns, dead-exit detection and immediate
  failover.  Exits that keep failing cool down instead of being hammered.
* **Async streaming** — stdout JSON events from the CLI are parsed line by
  line and re-emitted as OpenAI ``chat.completion.chunk`` SSE events, so both
  the native gateway (``/v1/chat/completions``, ``/v1/messages``) and the
  drop-in standalone relay (``gretong iii-relay``) stream properly.
* **Observability** — request/attempt counters, last error, exit health and
  catalog freshness are exposed through ``gretong iii status`` and ``/health``.
"""

from __future__ import annotations

import asyncio
import base64
import http.client
import io
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from email.utils import parsedate_to_datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import quote, unquote, urlsplit

from . import __version__
from .egress_supervisor import managed_exit_urls, managed_method, managed_state
from .paths import ensure_home, home_dir, store_dir, warp_dir
from .storelock import exclusive

USER_AGENT = f"gretong/{__version__}"

III_PREFIX = "@grt/iii/"
III_ROOT = "@grt/iii"
DEFAULT_MODELS_URL = "https://opencode.ai/inference/openai/v1/models"
DEFAULT_CHAT_URL = "https://opencode.ai/inference/openai/v1/chat/completions"
DEFAULT_EXITS = ["http://127.0.0.1:8123", "http://127.0.0.1:8125"]
# Optional local egress methods auto-discovered only when enabled in config
# and actually listening: Tor's SOCKS5 port (with its control port for
# NEWNYM circuit rotation) and local usque/WARP MASQUE HTTP proxies.  The
# usque default is the HTTP/2 pre-chained listener (Vision's double-layer
# style chain); add ``http://127.0.0.1:41000`` to ``usque_exits`` if the
# direct QUIC listener is usable on that host.
DEFAULT_TOR_SOCKS = "socks5h://127.0.0.1:9150"
DEFAULT_TOR_CONTROL = "127.0.0.1:9151"
DEFAULT_USQUE_EXITS = ["http://127.0.0.1:55102"]
# Built-in keyless per-IP quota providers tried as a last resort once every
# opencode.ai exit has failed.  Format: ``label|base-url|model`` (the token
# field is optional).  Both endpoints were verified live (HTTP 200) without
# an API key; their allowance is metered per source IP, so rotating the
# local exit pool multiplies the usable daily quota.  Limits change without
# notice -- the engine backs off per endpoint+exit pair on 429.
DEFAULT_IP_FALLBACK_PROVIDERS = [
    "pollinations|https://text.pollinations.ai/openai|openai-fast",
    "apisfreellm|https://api.apisfreellm.com/v1|free-ai",
]
LOCAL_PORT_PROBE_TTL_S = 2.0
LOCAL_EXIT_PROBE_TTL_S = 5.0
# The opencode.ai inference gateway rejects generic clients at the edge; this
# is the User-Agent the official opencode CLI sends.  It is a plain HTTP
# header (no account, token or local state is involved).
DIRECT_USER_AGENT = "opencode/latest/2.2.7/cli"
TRANSPORTS = ("direct", "cli")
EXIT_POLICIES = ("rotate", "sticky", "random")
MAX_ERROR_BODY = 65536

# Headers that must never leak from callers to the upstream inference edge.
# The direct bridge builds its upstream headers from scratch; this list is
# also applied as a final guard before a request leaves the process.
_STRIPPED_UPSTREAM_HEADERS = frozenset({
    "forwarded", "via", "x-real-ip", "x-forwarded-for", "x-forwarded-host",
    "x-forwarded-proto", "x-forwarded-port", "x-forwarded-server", "true-client-ip",
    "cf-connecting-ip", "cf-ipcountry", "x-client-ip", "x-cluster-client-ip",
    "proxy-authorization", "proxy-connection", "keep-alive", "te", "trailer",
    "transfer-encoding", "upgrade",
})

# Light browser-like header identities rotated per attempt (when
# ``rotate_headers`` is enabled).  They only vary harmless accept-language
# hints; TLS/HTTP2 fingerprint rotation comes from curl-impersonate below.
_HEADER_IDENTITIES: tuple[dict[str, str], ...] = (
    {"Accept-Language": "en-US,en;q=0.9"},
    {"Accept-Language": "en-US,en;q=0.8"},
    {"Accept-Language": "en-GB,en;q=0.9"},
    {"Accept-Language": "en;q=0.9"},
)
DEFAULT_IMPERSONATE_TARGET = "firefox147"
DEFAULT_IMPERSONATE_TARGETS = ("firefox147", "chrome136")
# Statuses where Vision-style pools immediately try another exit (or a
# pre-commit stream on another exit).  429 is handled specially via cooldowns
# and rotation; 4xx request-shape errors are returned without burning exits.
FAILOVER_STATUSES = frozenset({401, 403, 407, 408, 409, 425, 429, 500, 502, 503, 504})


def canonical_iii(model_id: str) -> str:
    """Return the public ``@grt/iii/<id>`` name for a catalog model id."""
    raw = str(model_id or "").strip()
    for prefix in (III_PREFIX, "iii/", "opencode/", "oc/"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    return III_PREFIX + raw.split("#", 1)[0].strip()


def is_iii_model(name: str) -> bool:
    """True for names that belong to the III engine rather than Workers AI."""
    raw = str(name or "").strip()
    return (
        raw in (III_ROOT, "iii")
        or raw.startswith((III_PREFIX, "iii/", "opencode/", "oc/"))
    )

# Last-resort names when neither the network nor a cache is available.  They
# are only suggestions for the CLI; the live catalog replaces them as soon as
# the first refresh succeeds.
BUILTIN_FALLBACK_MODELS = [
    "big-pickle",
    "mimo-v2.6-flash-free",
    "deepseek-v4.1-flash-free",
    "iceman-free",
    "nemotron-3.5-super-vl-free",
    "nemotron-3.5-lightning-free",
    "hy4-flash-free",
    "muse-ember-1.1-free",
]
PREFERRED_DEFAULT_MODELS = [
    "deepseek-v4.1-flash-free",
    "mimo-v2.6-flash-free",
    "big-pickle",
    "iceman-free",
]
FALLBACK_DIRECTIVES = "Reply to the last message. Be direct and useful."


class IiiError(RuntimeError):
    """Raised when no III attempt produced an answer.

    ``retry_after_s`` carries the upstream cooldown (from ``retryAfterMs`` or
    the configured limit cooldown) and ``limit`` marks quota/backpressure
    failures so HTTP layers can answer with ``429`` + ``Retry-After``.
    """

    def __init__(
        self,
        message: str = "",
        *,
        retry_after_s: float | None = None,
        limit: bool = False,
    ) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.limit = limit


class IiiBusyError(IiiError):
    """Raised when the bounded III work queue is full or waiting timed out."""

    busy = True

    def __init__(self, message: str = "III queue is full", *, retry_after_s: float = 1.0) -> None:
        super().__init__(message, retry_after_s=retry_after_s, limit=True)


@dataclass
class IiiCompletion:
    """Result compatible with :class:`gretong.upstream.Completion`."""

    stream: bool
    data: dict[str, Any] | None = None
    chunks: AsyncIterator[bytes] | None = None
    account: Any = None
    model: str = ""


# ------------------------------------------------------------------ config
def _auto_cli() -> str:
    env = os.environ.get("III_CLI", "").strip()
    if env:
        return os.path.expanduser(env)
    candidates: list[Path] = []
    if sys.platform.startswith("win"):
        candidates.append(Path(r"C:\opencode\opencode-cli.exe"))
    for name in ("opencode-cli", "opencode", "iii"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return str(candidates[0]) if candidates else ""


def normalize_exit(value: Any) -> str:
    """Normalise one exit proxy URL (bare host:port defaults to http://)."""
    text = str(value or "").strip().strip("\"'")
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    if text.endswith("/"):
        text = text.rstrip("/")
    return text


def _split_exits(value: Any) -> list[str]:
    if isinstance(value, str):
        raw = [p.strip() for p in value.split(",") if p.strip()]
    elif isinstance(value, list):
        raw = [str(p).strip() for p in value if str(p).strip()]
    else:
        raw = list(DEFAULT_EXITS)
    out: list[str] = []
    for item in raw:
        normalized = normalize_exit(item)
        if normalized and normalized not in out:
            out.append(normalized)
    return out


def _parse_ip_fallback_providers(value: Any) -> list[str]:
    """Normalise ``label|base-url|model[|token]`` per-IP fallback entries."""
    out: list[str] = []
    for item in value or []:
        text = str(item or "").strip()
        if not text:
            continue
        parts = [part.strip() for part in text.split("|")]
        if len(parts) < 3:
            continue
        label, base, model = parts[0], parts[1].rstrip("/"), parts[2]
        if not label or not base or not model:
            continue
        token = parts[3] if len(parts) > 3 else ""
        entry = f"{label}|{base}|{model}" + (f"|{token}" if token else "")
        if entry not in out:
            out.append(entry)
    return out


def ip_fallback_providers(cfg: "IiiConfig") -> list[dict[str, str]]:
    """Parsed per-IP fallback providers (``{}`` entries are skipped)."""
    out: list[dict[str, str]] = []
    for item in _parse_ip_fallback_providers(
        list(getattr(cfg, "ip_fallback_providers", None) or [])
    ):
        parts = item.split("|")
        if len(parts) < 3:
            continue
        out.append({
            "label": parts[0],
            "base_url": parts[1],
            "model": parts[2],
            "token": parts[3] if len(parts) > 3 else "",
        })
    return out


def ip_fallback_endpoint(base_url: str) -> str:
    """Chat-completions URL for a per-IP fallback base URL."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or base.endswith("/openai"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _parse_exit_weights(value: Any) -> dict[str, float]:
    """Normalise exit weights from a dict, JSON object or ``url=w;url=w`` text."""
    raw: dict[str, Any] = {}
    if isinstance(value, dict):
        raw = dict(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except Exception:
                data = {}
            if isinstance(data, dict):
                raw = data
        else:
            for part in re.split(r"[;,]", text):
                if "=" in part:
                    key, weight = part.rsplit("=", 1)
                    raw[key] = weight
    out: dict[str, float] = {}
    for key, weight in raw.items():
        normalized = normalize_exit(key)
        if not normalized:
            continue
        try:
            number = float(weight)
        except (TypeError, ValueError):
            continue
        if number > 0:
            out[normalized] = number
    return out


_BIND_RE = re.compile(r"^\s*BindAddress\s*=\s*(\S+)\s*$", re.IGNORECASE)


def warp_exit_urls() -> list[str]:
    """Discover local WARP wireproxy SOCKS5 exits from ``warp/*.conf``.

    Only direct transport can use SOCKS5 exits; ``effective_exits`` filters
    these out for the legacy CLI lane, which rejects SOCKS proxies.
    """
    out: list[str] = []
    wdir = warp_dir()
    if not wdir.is_dir():
        return out
    for conf in sorted(wdir.glob("*.conf")):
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
            match = _BIND_RE.match(line)
            if not match:
                continue
            hostport = match.group(1)
            if hostport.startswith("0.0.0.0:"):
                hostport = "127.0.0.1:" + hostport.rsplit(":", 1)[1]
            url = normalize_exit(f"socks5://{hostport}")
            if url and url not in out:
                out.append(url)
            break
    return out


_LOCAL_EXIT_CACHE: dict[str, tuple[float, bool]] = {}
_LOCAL_PORT_CACHE: dict[str, tuple[float, bool]] = {}
_LOCAL_EXIT_CACHE_LOCK = threading.Lock()


def _local_port_open(url: str, timeout: float = 0.2) -> bool:
    """Fast cached TCP check so discovery never blocks on dead local ports."""
    key = normalize_exit(url)
    if not key:
        return False
    now = time.monotonic()
    with _LOCAL_EXIT_CACHE_LOCK:
        cached = _LOCAL_PORT_CACHE.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
    host, port = _host_port(key)
    ok = False
    if host and port > 0:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                ok = True
        except OSError:
            ok = False
    with _LOCAL_EXIT_CACHE_LOCK:
        _LOCAL_PORT_CACHE[key] = (time.monotonic() + LOCAL_PORT_PROBE_TTL_S, ok)
    return ok


def _local_exit_ready(url: str, timeout: float = 1.0) -> bool:
    """Cached protocol check for auto-discovered local exits.

    A listening port is not enough: a dead usque tunnel still accepts TCP
    before failing or stalling on CONNECT, and Tor can be listening before a
    usable SOCKS session exists.  SOCKS candidates get a greeting; HTTP
    proxies must complete a CONNECT status line to the inference edge.
    """
    key = normalize_exit(url)
    if not key:
        return False
    now = time.monotonic()
    with _LOCAL_EXIT_CACHE_LOCK:
        cached = _LOCAL_EXIT_CACHE.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
    host, port = _host_port(key)
    ok = False
    if host and port > 0:
        try:
            with socket.create_connection((host, port), timeout=min(timeout, 0.5)) as sock:
                sock.settimeout(timeout)
                scheme = key.lower().split("://", 1)[0]
                if scheme.startswith("socks"):
                    sock.sendall(b"\x05\x01\x00")
                    reply = sock.recv(2)
                    ok = len(reply) == 2 and reply[0] == 5 and reply[1] == 0
                else:
                    request = (
                        "CONNECT opencode.ai:443 HTTP/1.1\r\n"
                        "Host: opencode.ai:443\r\n"
                        "Proxy-Connection: keep-alive\r\n\r\n"
                    ).encode("ascii")
                    sock.sendall(request)
                    line = b""
                    while b"\n" not in line and len(line) < 256:
                        chunk = sock.recv(256 - len(line))
                        if not chunk:
                            break
                        line += chunk
                    ok = bool(re.match(rb"HTTP/\d(?:\.\d)?\s+200\b", line))
        except OSError:
            ok = False
    with _LOCAL_EXIT_CACHE_LOCK:
        _LOCAL_EXIT_CACHE[key] = (time.monotonic() + LOCAL_EXIT_PROBE_TTL_S, ok)
    return ok


def local_auto_exits(cfg: "IiiConfig") -> list[str]:
    """Local Tor/usque exits that are enabled and currently usable.

    Only the direct transport uses these; opt in with ``include_tor`` /
    ``include_usque``.  Unusable candidates are skipped instead of being
    probed on every request, and recovered listeners are picked up within
    ``LOCAL_EXIT_PROBE_TTL_S``.
    """
    if getattr(cfg, "transport", "direct") == "cli":
        return []
    out: list[str] = []
    if getattr(cfg, "include_tor", False):
        url = normalize_exit(getattr(cfg, "tor_socks_url", "") or "")
        if url and _local_port_open(url):
            out.append(url)
    if getattr(cfg, "include_usque", False):
        for item in getattr(cfg, "usque_exits", None) or []:
            url = normalize_exit(item)
            if url and url not in out and _local_port_open(url):
                out.append(url)
    return out


def _is_local_auto_proxy(cfg: "IiiConfig", proxy: str | None) -> bool:
    """True for configured Tor/usque local candidates (protocol-probed later)."""
    if not proxy or getattr(cfg, "transport", "direct") == "cli":
        return False
    route = normalize_exit(proxy)
    if not route:
        return False
    tor = normalize_exit(getattr(cfg, "tor_socks_url", "") or "")
    if tor and route == tor:
        return True
    for item in getattr(cfg, "usque_exits", None) or []:
        if normalize_exit(item) == route:
            return True
    if getattr(cfg, "auto_egress", True):
        for item in managed_exit_urls():
            if normalize_exit(item) == route:
                return True
    return False


def effective_exits(cfg: "IiiConfig") -> list[str]:
    """Configured exits merged with ``exit_file`` and auto-discovered local routes."""
    out: list[str] = []
    for item in cfg.exits:
        normalized = normalize_exit(item)
        if normalized and normalized not in out:
            out.append(normalized)
    path = (cfg.exit_file or "").strip()
    if path:
        try:
            text = Path(path).expanduser().read_text(encoding="utf-8-sig")
        except OSError:
            text = ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            for part in line.split(","):
                normalized = normalize_exit(part)
                if normalized and normalized not in out:
                    out.append(normalized)
    # WARP SOCKS5 slots and Tor/usque proxies are direct-transport-only (the
    # legacy CLI rejects SOCKS and keeps its original explicit exit list).
    if getattr(cfg, "include_warp", True) and getattr(cfg, "transport", "direct") != "cli":
        for url in warp_exit_urls():
            if url not in out:
                out.append(url)
    if getattr(cfg, "transport", "direct") != "cli":
        for url in local_auto_exits(cfg):
            if url not in out:
                out.append(url)
        if getattr(cfg, "auto_egress", True):
            for url in managed_exit_urls():
                normalized = normalize_exit(url)
                if normalized and normalized not in out:
                    out.append(normalized)
    return out


def _bool_env(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


@dataclass
class IiiConfig:
    enabled: bool | None = None          # None = auto (enabled when the transport is usable)
    # ``direct`` is the stateless OpenAI-compatible HTTP bridge: messages,
    # tools and generation options are forwarded verbatim to the upstream
    # inference endpoint.  ``cli`` is the legacy opencode-cli agent lane, which
    # runs inside a local workspace and injects local agent context.
    transport: str = "direct"
    direct_user_agent: str = ""
    cli: str = ""
    profile: str = ""
    work: str = ""
    exits: list[str] = field(default_factory=lambda: list(DEFAULT_EXITS))
    # Exit pool selection across ``exits``: ``rotate`` = round-robin (legacy
    # default), ``sticky`` = stay on the last healthy exit until it fails,
    # ``random`` = weighted random without immediate repeat.  Unhealthy or
    # cooling exits are always skipped first.
    exit_policy: str = "rotate"
    exit_weights: dict[str, float] = field(default_factory=dict)
    # Auto-discover local WARP wireproxy SOCKS5 slots (warp/*.conf) for the
    # direct transport; they are appended to ``exits`` and rotated on 429.
    include_warp: bool = True
    # Optional local egress methods (direct transport only): Tor SOCKS5 with
    # control-port NEWNYM rotation, and usque/WARP MASQUE HTTP proxies.
    # Both default off because they depend on external local services; they
    # are added to the exit pool only while they are actually listening.
    include_tor: bool = False
    tor_socks_url: str = DEFAULT_TOR_SOCKS
    tor_control_url: str = DEFAULT_TOR_CONTROL
    include_usque: bool = False
    usque_exits: list[str] = field(default_factory=lambda: list(DEFAULT_USQUE_EXITS))
    # Zero-config local egress supervisor: the gateway/relay entry points
    # keep Tor/usque/WARP alive and add the managed exits published in
    # ``egress/state.json`` to the direct pool without extra flags.
    # ``include_tor``/``include_usque`` remain explicit discovery switches
    # for externally managed listeners.
    auto_egress: bool = True
    rotate_on_limit: bool = True
    rotate_script: str = ""
    rotate_timeout_s: float = 90.0
    rotate_min_interval_s: float = 20.0
    rotate_max_per_request: int = 2
    timeout_s: int = 300
    max_parallel: int = 4
    direct_first: bool = True
    direct_cooldown_s: float = 60.0
    exit_cooldown_s: float = 120.0
    # Bounded silent retry while every route is rate-limited (Vision-style
    # short window).  0 disables waiting inside the request.
    limit_retry_window_s: float = 0.0
    limit_retry_interval_s: float = 15.0
    # Rotate browser-like identity headers per attempt, and optionally the
    # curl-impersonate TLS/HTTP2 profile (when ``curl_impersonate`` is set).
    rotate_headers: bool = True
    # Path to ``curl-impersonate``, or "auto" to find the bundled binary.
    # Empty / "off" keeps the pure-stdlib HTTP transport.
    curl_impersonate: str = ""
    curl_impersonate_target: str = DEFAULT_IMPERSONATE_TARGET
    curl_impersonate_targets: list[str] = field(default_factory=list)
    # Optional external helper for double-layer exits (e.g. WARP-over-Psiphon).
    # Bundled wireproxy/usque cannot chain through an upstream proxy; this hook
    # runs your helper when the pool is empty and then re-reads exit_file.
    double_layer_script: str = ""
    # Bounded queue + quota cooldown defaults.
    max_queue: int = 64
    queue_timeout_s: float = 20.0
    limit_cooldown_s: float = 300.0
    exit_file: str = ""
    persist_state: bool = True
    # Optional relay-only fallback to an OpenAI-compatible gateway.
    fallback_base_url: str = ""
    fallback_model: str = ""
    # Ordered fallback-gateway models tried before giving up on the gateway.
    # ``fallback_model`` stays the primary (and is still accepted as a
    # comma-separated list for older configs).
    fallback_models: list[str] = field(default_factory=list)
    fallback_token: str = ""
    fallback_timeout_s: float = 120.0
    # Relay-only: try the fallback gateway FIRST (Workers AI pool) and use the
    # local opencode CLI only when that lane fails.  Keeps remote/9Router
    # traffic off the agentic CLI workspace on this host.
    fallback_first: bool = False
    # Optional per-IP quota last-resort providers (direct transport only).
    # Each entry is ``label|base-url|model`` or ``label|base-url|model|token``
    # and is tried in order once EVERY opencode.ai exit has failed (429/free
    # usage limit, transport error or all routes cooling down).  These are
    # keyless OpenAI-compatible endpoints (e.g. Pollinations Classic,
    # APIsFreeLLM) whose daily allowance is metered per IP address, so the
    # local exit pool (Psiphon/WARP/Tor/usque) multiplies the daily quota;
    # each endpoint+exit pair gets its own cooldown.  Entries are opt-in:
    # ``include_ip_fallbacks`` toggles the built-in keyless per-IP providers,
    # ``ip_fallback_exits`` may pin the exits they use (empty = the normal
    # pooled exit plan, plus the direct route), and
    # ``ip_fallback_min_interval_s`` throttles how often a provider is tried
    # so a failing endpoint is not hammered.  Answers are fully buffered
    # (streaming is emulated from the final JSON body), and only requests
    # whose payloads stay inside each provider's published limits should be
    # enabled -- providers such as Pollinations Classic cap prompt size and
    # daily replies per IP.
    include_ip_fallbacks: bool = True
    # Hedge the first direct round: race up to this many planned exits
    # concurrently (capped by ``max_parallel`` work slots) and take the first
    # success/first chunk, cancelling the losers.  ``0`` or ``1`` keeps the
    # legacy sequential sweep.  Only the first round is hedged; rotations and
    # the limit-retry window stay sequential, and each attempt still holds
    # exactly one work slot, so backpressure is unchanged.
    hedge_parallel_attempts: int = 4
    ip_fallback_providers: list[str] = field(default_factory=lambda: list(DEFAULT_IP_FALLBACK_PROVIDERS))
    ip_fallback_exits: list[str] = field(default_factory=list)
    ip_fallback_min_interval_s: float = 45.0
    # Timeout for one per-IP fallback attempt.
    ip_fallback_timeout_s: float = 60.0
    models_url: str = DEFAULT_MODELS_URL
    models_ttl_s: float = 1800.0
    # The opencode /models feed is authoritative by default.  Set this to True
    # to intersect the feed with `opencode-cli --standalone models` (the CLI
    # list can differ between profiles and lag behind the feed).
    verify_cli_models: bool = False
    cli_probe_timeout_s: float = 30.0
    default_model: str = ""
    pinned_models: list[str] = field(default_factory=list)
    exclude_models: list[str] = field(default_factory=list)
    strict_models: bool = False
    relay_token: str = ""
    monitor_interval_s: float = 300.0
    sync_nine_router: bool = False
    nine_router_db: str = ""
    nine_router_combo: str = "iii"
    nine_router_prefix: str = "iii"

    @classmethod
    def path(cls) -> Path:
        return store_dir() / "iii.json"

    @classmethod
    def load(cls) -> "IiiConfig":
        ensure_home()
        raw: dict[str, Any] = {}
        path = cls.path()
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    raw = data
            except Exception:
                raw = {}
        cfg = cls()
        # File values first.
        if "enabled" in raw:
            value = raw.get("enabled")
            cfg.enabled = None if value is None else bool(value)
        transport = str(raw.get("transport") or "direct").strip().lower()
        cfg.transport = transport if transport in TRANSPORTS else "direct"
        cfg.direct_user_agent = str(raw.get("direct_user_agent") or "")
        cfg.cli = str(raw.get("cli") or "")
        cfg.profile = str(raw.get("profile") or "")
        cfg.work = str(raw.get("work") or "")
        if "exits" in raw:
            cfg.exits = _split_exits(raw.get("exits"))
        for key, caster in (
            ("timeout_s", int), ("max_parallel", int), ("hedge_parallel_attempts", int), ("direct_cooldown_s", float),
            ("exit_cooldown_s", float), ("models_ttl_s", float), ("cli_probe_timeout_s", float),
            ("monitor_interval_s", float), ("max_queue", int), ("queue_timeout_s", float),
            ("limit_cooldown_s", float), ("fallback_timeout_s", float),
            ("rotate_timeout_s", float), ("rotate_min_interval_s", float),
            ("rotate_max_per_request", int),
            ("limit_retry_window_s", float), ("limit_retry_interval_s", float),
            ("ip_fallback_min_interval_s", float), ("ip_fallback_timeout_s", float),
        ):
            if raw.get(key) is not None:
                try:
                    setattr(cfg, key, caster(raw[key]))
                except (TypeError, ValueError):
                    pass
        for key in (
            "direct_first", "verify_cli_models", "strict_models", "sync_nine_router",
            "persist_state", "fallback_first", "include_warp", "include_tor",
            "include_usque", "rotate_on_limit", "rotate_headers", "auto_egress",
            "include_ip_fallbacks",
        ):
            if key in raw:
                setattr(cfg, key, bool(raw[key]))
        for key in (
            "models_url", "default_model", "relay_token", "nine_router_db",
            "exit_file", "fallback_base_url", "fallback_model", "fallback_token",
            "rotate_script", "exit_policy", "curl_impersonate",
            "curl_impersonate_target", "double_layer_script",
            "tor_socks_url", "tor_control_url",
        ):
            if key in raw and raw.get(key) is not None:
                setattr(cfg, key, str(raw[key]))
        for key in ("nine_router_combo", "nine_router_prefix"):
            if raw.get(key):
                setattr(cfg, key, str(raw[key]))
        for key in (
            "pinned_models", "exclude_models", "fallback_models",
            "curl_impersonate_targets", "usque_exits",
            "ip_fallback_providers", "ip_fallback_exits",
        ):
            if isinstance(raw.get(key), list):
                setattr(cfg, key, [str(x).strip() for x in raw[key] if str(x).strip()])
        if isinstance(raw.get("exit_weights"), dict):
            cfg.exit_weights = _parse_exit_weights(raw["exit_weights"])

        # Environment overrides (same names as the legacy relay where possible).
        if os.environ.get("III_TRANSPORT"):
            transport = os.environ["III_TRANSPORT"].strip().lower()
            cfg.transport = transport if transport in TRANSPORTS else "direct"
        if os.environ.get("III_DIRECT_USER_AGENT"):
            cfg.direct_user_agent = os.environ["III_DIRECT_USER_AGENT"]
        if os.environ.get("III_CLI"):
            cfg.cli = os.environ["III_CLI"]
        if os.environ.get("III_PROFILE"):
            cfg.profile = os.environ["III_PROFILE"]
        if os.environ.get("III_WORK"):
            cfg.work = os.environ["III_WORK"]
        if os.environ.get("III_EXITS") is not None:
            cfg.exits = _split_exits(os.environ.get("III_EXITS", ""))
        if os.environ.get("III_TIMEOUT"):
            try:
                cfg.timeout_s = int(os.environ["III_TIMEOUT"])
            except ValueError:
                pass
        if os.environ.get("III_MAX_PARALLEL"):
            try:
                cfg.max_parallel = max(1, int(os.environ["III_MAX_PARALLEL"]))
            except ValueError:
                pass
        if os.environ.get("III_HEDGE_ATTEMPTS"):
            try:
                cfg.hedge_parallel_attempts = max(0, int(os.environ["III_HEDGE_ATTEMPTS"]))
            except ValueError:
                pass
        if os.environ.get("III_MODELS_URL"):
            cfg.models_url = os.environ["III_MODELS_URL"]
        if os.environ.get("III_MODELS_TTL"):
            try:
                cfg.models_ttl_s = float(os.environ["III_MODELS_TTL"])
            except ValueError:
                pass
        for env_name, key, caster in (
            ("III_MAX_QUEUE", "max_queue", int),
            ("III_QUEUE_TIMEOUT", "queue_timeout_s", float),
            ("III_LIMIT_COOLDOWN", "limit_cooldown_s", float),
            ("III_FALLBACK_TIMEOUT", "fallback_timeout_s", float),
            ("III_ROTATE_TIMEOUT", "rotate_timeout_s", float),
            ("III_ROTATE_MIN_INTERVAL", "rotate_min_interval_s", float),
            ("III_ROTATE_MAX_PER_REQUEST", "rotate_max_per_request", int),
            ("III_LIMIT_RETRY_WINDOW", "limit_retry_window_s", float),
            ("III_LIMIT_RETRY_INTERVAL", "limit_retry_interval_s", float),
            ("III_IP_FALLBACK_MIN_INTERVAL", "ip_fallback_min_interval_s", float),
            ("III_IP_FALLBACK_TIMEOUT", "ip_fallback_timeout_s", float),
        ):
            if os.environ.get(env_name):
                try:
                    setattr(cfg, key, caster(os.environ[env_name]))
                except ValueError:
                    pass
        for env_name, key in (
            ("III_EXITS_FILE", "exit_file"),
            ("III_FALLBACK_URL", "fallback_base_url"),
            ("III_FALLBACK_MODEL", "fallback_model"),
            ("III_FALLBACK_TOKEN", "fallback_token"),
            ("III_ROTATE_SCRIPT", "rotate_script"),
            ("III_EXIT_POLICY", "exit_policy"),
            ("III_CURL_IMPERSONATE", "curl_impersonate"),
            ("III_CURL_IMPERSONATE_TARGET", "curl_impersonate_target"),
            ("III_DOUBLE_LAYER_SCRIPT", "double_layer_script"),
            ("III_TOR_SOCKS", "tor_socks_url"),
            ("III_TOR_CONTROL", "tor_control_url"),
        ):
            if os.environ.get(env_name):
                setattr(cfg, key, os.environ[env_name])
        if os.environ.get("III_USQUE_EXITS") is not None:
            cfg.usque_exits = [
                part.strip() for part in os.environ["III_USQUE_EXITS"].split(",") if part.strip()
            ]
        if os.environ.get("III_IP_FALLBACK_PROVIDERS") is not None:
            cfg.ip_fallback_providers = [
                part.strip() for part in os.environ["III_IP_FALLBACK_PROVIDERS"].split(";") if part.strip()
            ]
        if os.environ.get("III_IP_FALLBACK_EXITS") is not None:
            cfg.ip_fallback_exits = _split_exits(os.environ["III_IP_FALLBACK_EXITS"])
        if os.environ.get("III_FALLBACK_MODELS"):
            cfg.fallback_models = [
                part.strip() for part in os.environ["III_FALLBACK_MODELS"].split(",") if part.strip()
            ]
        if os.environ.get("III_CURL_IMPERSONATE_TARGETS"):
            cfg.curl_impersonate_targets = [
                part.strip() for part in os.environ["III_CURL_IMPERSONATE_TARGETS"].split(",") if part.strip()
            ]
        if os.environ.get("III_EXIT_WEIGHTS"):
            cfg.exit_weights = _parse_exit_weights(os.environ["III_EXIT_WEIGHTS"])
        parsed_persist = _bool_env("III_PERSIST_STATE")
        if parsed_persist is not None:
            cfg.persist_state = parsed_persist
        for key, env_name in (
            ("direct_first", "III_DIRECT_FIRST"),
            ("verify_cli_models", "III_VERIFY_CLI_MODELS"),
            ("strict_models", "III_STRICT_MODELS"),
            ("sync_nine_router", "III_SYNC_NINE_ROUTER"),
            ("fallback_first", "III_FALLBACK_FIRST"),
            ("include_warp", "III_INCLUDE_WARP"),
            ("include_tor", "III_INCLUDE_TOR"),
            ("include_usque", "III_INCLUDE_USQUE"),
            ("auto_egress", "III_AUTO_EGRESS"),
            ("include_ip_fallbacks", "III_IP_FALLBACKS"),
            ("rotate_on_limit", "III_ROTATE_ON_LIMIT"),
            ("rotate_headers", "III_ROTATE_HEADERS"),
        ):
            parsed = _bool_env(env_name)
            if parsed is not None:
                setattr(cfg, key, parsed)
        if os.environ.get("III_RELAY_MONITOR_S"):
            try:
                cfg.monitor_interval_s = float(os.environ["III_RELAY_MONITOR_S"])
            except ValueError:
                pass
        if os.environ.get("III_RELAY_TOKEN") is not None:
            cfg.relay_token = os.environ.get("III_RELAY_TOKEN", "")
        for key, env_name in (
            ("nine_router_db", "NINEROUTER_DB"),
            ("nine_router_combo", "NINEROUTER_COMBO"),
            ("nine_router_prefix", "NINEROUTER_PREFIX"),
        ):
            if os.environ.get(env_name):
                setattr(cfg, key, os.environ[env_name])
        if _bool_env("III_DISABLED"):
            cfg.enabled = False

        if not cfg.cli:
            cfg.cli = _auto_cli()
        cli_dir = Path(cfg.cli).expanduser().parent if cfg.cli else None
        if not cfg.profile:
            sibling = cli_dir / "profile" if cli_dir else None
            cfg.profile = str(sibling) if sibling and sibling.exists() else str(home_dir() / "iii-profile")
        if not cfg.work:
            sibling = cli_dir / "work" if cli_dir else None
            cfg.work = str(sibling) if sibling and sibling.exists() else str(home_dir() / "iii-work")
        cfg.exits = _split_exits(cfg.exits) if cfg.exits else []
        cfg.tor_socks_url = normalize_exit(cfg.tor_socks_url) if str(cfg.tor_socks_url or "").strip() else ""
        cfg.tor_control_url = str(cfg.tor_control_url or "").strip()
        usque: list[str] = []
        for item in cfg.usque_exits or []:
            normalized = normalize_exit(item)
            if normalized and normalized not in usque:
                usque.append(normalized)
        cfg.usque_exits = usque
        cfg.max_parallel = max(1, int(cfg.max_parallel or 1))
        cfg.hedge_parallel_attempts = max(0, int(cfg.hedge_parallel_attempts or 0))
        cfg.timeout_s = max(5, int(cfg.timeout_s or 300))
        cfg.max_queue = max(0, int(cfg.max_queue if cfg.max_queue is not None else 64))
        cfg.queue_timeout_s = max(0.1, float(cfg.queue_timeout_s or 20.0))
        cfg.limit_cooldown_s = max(1.0, float(cfg.limit_cooldown_s or 300.0))
        cfg.fallback_timeout_s = max(5.0, float(cfg.fallback_timeout_s or 120.0))
        cfg.rotate_timeout_s = max(5.0, float(cfg.rotate_timeout_s or 90.0))
        cfg.rotate_min_interval_s = max(0.0, float(cfg.rotate_min_interval_s if cfg.rotate_min_interval_s is not None else 20.0))
        cfg.rotate_max_per_request = max(0, int(cfg.rotate_max_per_request if cfg.rotate_max_per_request is not None else 2))
        cfg.exit_policy = str(cfg.exit_policy or "rotate").strip().lower()
        if cfg.exit_policy not in EXIT_POLICIES:
            cfg.exit_policy = "rotate"
        cfg.exit_weights = _parse_exit_weights(cfg.exit_weights)
        cfg.limit_retry_window_s = max(0.0, float(cfg.limit_retry_window_s or 0.0))
        cfg.limit_retry_interval_s = max(0.05, float(cfg.limit_retry_interval_s or 15.0))
        cfg.ip_fallback_min_interval_s = max(0.0, float(cfg.ip_fallback_min_interval_s if cfg.ip_fallback_min_interval_s is not None else 45.0))
        cfg.ip_fallback_timeout_s = max(5.0, float(cfg.ip_fallback_timeout_s or 60.0))
        cfg.ip_fallback_providers = _parse_ip_fallback_providers(cfg.ip_fallback_providers)
        cfg.ip_fallback_exits = _split_exits(cfg.ip_fallback_exits) if cfg.ip_fallback_exits else []
        raw_curl = str(cfg.curl_impersonate or "").strip()
        if raw_curl.lower() in ("", "off", "none", "0", "false", "no", "disabled"):
            cfg.curl_impersonate = ""
        elif raw_curl.lower() in ("auto", "1", "true", "on", "yes"):
            cfg.curl_impersonate = "auto"
        else:
            cfg.curl_impersonate = raw_curl
        cfg.curl_impersonate_target = str(cfg.curl_impersonate_target or DEFAULT_IMPERSONATE_TARGET).strip() or DEFAULT_IMPERSONATE_TARGET
        cfg.curl_impersonate_targets = [
            str(t).strip() for t in (cfg.curl_impersonate_targets or []) if str(t).strip()
        ]
        cfg.double_layer_script = str(cfg.double_layer_script or "").strip()
        cfg.monitor_interval_s = max(15.0, float(cfg.monitor_interval_s or 300.0))
        cfg.nine_router_combo = (cfg.nine_router_combo or "iii").strip() or "iii"
        cfg.nine_router_prefix = (cfg.nine_router_prefix or "iii").strip().rstrip("/") or "iii"
        return cfg

    @property
    def cli_exists(self) -> bool:
        return bool(self.cli) and Path(self.cli).expanduser().exists()

    @property
    def effective_enabled(self) -> bool:
        if self.enabled is None:
            # The direct HTTP bridge needs no CLI binary or local workspace.
            if self.transport == "cli":
                return self.cli_exists
            return True
        return bool(self.enabled)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "transport": self.transport,
            "direct_user_agent": self.direct_user_agent,
            "cli": self.cli,
            "profile": self.profile,
            "work": self.work,
            "exits": list(self.exits),
            "exit_policy": self.exit_policy,
            "exit_weights": dict(self.exit_weights),
            "include_warp": self.include_warp,
            "include_tor": self.include_tor,
            "tor_socks_url": self.tor_socks_url,
            "tor_control_url": self.tor_control_url,
            "include_usque": self.include_usque,
            "usque_exits": list(self.usque_exits),
            "auto_egress": self.auto_egress,
            "rotate_on_limit": self.rotate_on_limit,
            "rotate_script": self.rotate_script,
            "rotate_timeout_s": self.rotate_timeout_s,
            "rotate_min_interval_s": self.rotate_min_interval_s,
            "rotate_max_per_request": self.rotate_max_per_request,
            "rotate_headers": self.rotate_headers,
            "curl_impersonate": self.curl_impersonate,
            "curl_impersonate_target": self.curl_impersonate_target,
            "curl_impersonate_targets": list(self.curl_impersonate_targets),
            "double_layer_script": self.double_layer_script,
            "timeout_s": self.timeout_s,
            "max_parallel": self.max_parallel,
            "hedge_parallel_attempts": self.hedge_parallel_attempts,
            "direct_first": self.direct_first,
            "direct_cooldown_s": self.direct_cooldown_s,
            "exit_cooldown_s": self.exit_cooldown_s,
            "limit_retry_window_s": self.limit_retry_window_s,
            "limit_retry_interval_s": self.limit_retry_interval_s,
            "max_queue": self.max_queue,
            "queue_timeout_s": self.queue_timeout_s,
            "limit_cooldown_s": self.limit_cooldown_s,
            "exit_file": self.exit_file,
            "persist_state": self.persist_state,
            "fallback_base_url": self.fallback_base_url,
            "fallback_model": self.fallback_model,
            "fallback_models": list(self.fallback_models),
            "fallback_token": self.fallback_token,
            "fallback_timeout_s": self.fallback_timeout_s,
            "fallback_first": self.fallback_first,
            "include_ip_fallbacks": self.include_ip_fallbacks,
            "ip_fallback_providers": list(self.ip_fallback_providers),
            "ip_fallback_exits": list(self.ip_fallback_exits),
            "ip_fallback_min_interval_s": self.ip_fallback_min_interval_s,
            "ip_fallback_timeout_s": self.ip_fallback_timeout_s,
            "models_url": self.models_url,
            "models_ttl_s": self.models_ttl_s,
            "verify_cli_models": self.verify_cli_models,
            "cli_probe_timeout_s": self.cli_probe_timeout_s,
            "default_model": self.default_model,
            "pinned_models": list(self.pinned_models),
            "exclude_models": list(self.exclude_models),
            "strict_models": self.strict_models,
            "relay_token": self.relay_token,
            "monitor_interval_s": self.monitor_interval_s,
            "sync_nine_router": self.sync_nine_router,
            "nine_router_db": self.nine_router_db,
            "nine_router_combo": self.nine_router_combo,
            "nine_router_prefix": self.nine_router_prefix,
        }

    def save(self) -> None:
        ensure_home()
        path = self.path()
        # Persist the effective values; environment variables continue to win on load.
        data = json.dumps(self.to_dict(), indent=2, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".iii-", suffix=".json", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data + "\n")
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ----------------------------------------------------------------- catalog
@dataclass
class IiiModel:
    id: str
    name: str = ""
    type: str = "chat"
    context: int = 0
    max_output: int = 0
    apis: list[str] = field(default_factory=list)
    recommended_api: str = ""
    modalities: list[str] = field(default_factory=list)
    reasoning: bool = False
    tools: bool = False
    source: str = "upstream"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name or self.id, "type": self.type,
            "context": self.context, "max_output": self.max_output, "apis": list(self.apis),
            "recommended_api": self.recommended_api, "modalities": list(self.modalities),
            "reasoning": self.reasoning, "tools": self.tools, "source": self.source,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "IiiModel":
        return cls(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or raw.get("id") or ""),
            type=str(raw.get("type") or "chat"),
            context=int(raw.get("context") or 0),
            max_output=int(raw.get("max_output") or 0),
            apis=[str(a) for a in raw.get("apis") or []],
            recommended_api=str(raw.get("recommended_api") or ""),
            modalities=[str(m) for m in raw.get("modalities") or []],
            reasoning=bool(raw.get("reasoning")),
            tools=bool(raw.get("tools")),
            source=str(raw.get("source") or "upstream"),
        )

    @property
    def public_id(self) -> str:
        return III_PREFIX + self.id


def _price(value: Any) -> float:
    if isinstance(value, dict):
        raw = value.get("price")
        try:
            return float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def parse_free_models(payload: Any) -> list[IiiModel]:
    """Select free chat models from an opencode.ai ``/models`` payload.

    A model qualifies when it is a chat model with zero text input/output
    price and exposes either the OpenAI chat-completions or responses API
    (the III CLI can drive both; e.g. ``muse-ember-1.1-free`` uses
    ``responses``).
    """
    items: list[Any] = []
    if isinstance(payload, dict):
        for key in ("data", "models", "result"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
    elif isinstance(payload, list):
        items = payload
    out: list[IiiModel] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        if str(item.get("type") or "chat") != "chat":
            continue
        cost = ((item.get("cost") or {}).get("text") or {}) if isinstance(item.get("cost"), dict) else {}
        if _price(cost.get("input")) > 0 or _price(cost.get("output")) > 0:
            continue
        api = item.get("api") if isinstance(item.get("api"), dict) else {}
        apis = [str(k) for k in api.keys()]
        if not any(a in ("chat-completions", "responses") for a in apis):
            continue
        caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
        limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
        modalities = item.get("modalities") if isinstance(item.get("modalities"), dict) else {}
        tools_cap = caps.get("tools")
        out.append(IiiModel(
            id=mid,
            name=str(item.get("name") or mid),
            type="chat",
            context=int(limit.get("context") or 0),
            max_output=int(limit.get("output") or 0),
            apis=apis,
            recommended_api=str(item.get("recommended_api") or ""),
            modalities=[str(m) for m in (modalities.get("input") or [])],
            reasoning=bool(isinstance(caps.get("reasoning"), dict) and caps["reasoning"].get("supported", True)),
            tools=bool(isinstance(tools_cap, dict) and tools_cap.get("supported")) or bool(tools_cap is True),
            source="upstream",
        ))
        seen.add(mid)
    return out


def parse_cli_models(text: str) -> list[str]:
    """Parse ``opencode-cli models`` output into bare model ids."""
    out: list[str] = []
    seen: set[str] = set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("opencode/"):
            continue
        mid = line[len("opencode/"):].strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


def _fetch_json_sync(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        if getattr(resp, "status", 200) >= 400:
            raise IiiError(f"model feed answered {resp.status}")
        return json.loads(resp.read().decode("utf-8", "replace"))


async def default_fetcher(url: str) -> Any:
    """Fetch the model feed using the standard library only."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(_fetch_json_sync, url), timeout=25.0)
    except asyncio.TimeoutError:
        raise IiiError("model feed timed out") from None


async def default_cli_lister(cfg: IiiConfig) -> list[str] | None:
    if not cfg.cli_exists:
        return None
    env = build_env(cfg, None)
    try:
        proc = await asyncio.create_subprocess_exec(
            cfg.cli, "--standalone", "models",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except Exception:
        return None
    try:
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=max(5.0, float(cfg.cli_probe_timeout_s)))
    except asyncio.TimeoutError:
        _kill(proc)
        return None
    except Exception:
        _kill(proc)
        return None
    text = (stdout or b"").decode("utf-8", "replace")
    listed = parse_cli_models(text)
    return listed or None


class IiiCatalog:
    """Dynamic free-model catalog with disk cache."""

    def __init__(
        self,
        cache_path: Path | None = None,
        config_loader: Callable[[], IiiConfig] | None = None,
        fetcher: Callable[[str], Awaitable[Any]] | None = None,
        cli_lister: Callable[[IiiConfig], Awaitable[list[str] | None]] | None = None,
    ) -> None:
        ensure_home()
        self.cache_path = cache_path or (store_dir() / "iii-models.json")
        self.config_loader = config_loader or IiiConfig.load
        self.fetcher = fetcher or default_fetcher
        self.cli_lister = cli_lister or default_cli_lister
        self._lock = asyncio.Lock()
        self._cache: dict[str, Any] | None = None
        self.last_refresh_error: str = ""
        self.last_refresh_s: float = 0.0

    # ------------------------------------------------------------- cache io
    def load_cache(self) -> dict[str, Any]:
        if self._cache is not None:
            return self._cache
        if self.cache_path.exists():
            try:
                raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._cache = raw
                    return raw
            except Exception:
                pass
        self._cache = {}
        return self._cache

    def _write_cache(self, data: dict[str, Any]) -> None:
        self._cache = data
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".iii-models-", suffix=".json", dir=str(self.cache_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, separators=(",", ":"), ensure_ascii=False)
            os.replace(tmp, self.cache_path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def invalidate(self) -> None:
        self._cache = None

    # -------------------------------------------------------------- queries
    def has_cache(self) -> bool:
        return isinstance(self.load_cache().get("models"), list) and bool(self.load_cache().get("fetched_at"))

    def _raw_models(self) -> list[IiiModel]:
        cache = self.load_cache()
        items = cache.get("models")
        if isinstance(items, list) and cache.get("fetched_at"):
            return [IiiModel.from_dict(x) for x in items if isinstance(x, dict) and x.get("id")]
        # Last resort: builtin names, marked as fallback.
        return [IiiModel(id=mid, name=mid, source="fallback") for mid in BUILTIN_FALLBACK_MODELS]

    def models(self) -> list[IiiModel]:
        cfg = self.config_loader()
        excluded = set(cfg.exclude_models)
        return [m for m in self._raw_models() if m.id not in excluded]

    def ids(self) -> list[str]:
        return [m.id for m in self.models()]

    def get(self, model_id: str) -> IiiModel | None:
        for model in self.models():
            if model.id == model_id:
                return model
        return None

    def describe(self) -> dict[str, Any]:
        cache = self.load_cache()
        fetched = float(cache.get("fetched_at") or 0)
        ttl = float(self.config_loader().models_ttl_s or 1800)
        return {
            "count": len(self.models()),
            "source": str(cache.get("source") or "fallback"),
            "fetched_at": fetched,
            "age_s": int(time.time() - fetched) if fetched else None,
            "stale": (not fetched) or (time.time() - fetched) > ttl,
            "candidates": int(cache.get("candidates") or 0),
            "verify_cli_models": bool(self.config_loader().verify_cli_models),
            "cli_checked_at": float(cache.get("cli_checked_at") or 0) or None,
            "cli_models": list(cache.get("cli_models") or []),
            "last_error": self.last_refresh_error,
        }

    def resolve_id(self, name: str) -> str | None:
        """Resolve a user supplied model name to a catalog id.

        Accepts ``@grt/iii/<id>``, ``iii/<id>``, ``opencode/<id>``, ``oc/<id>``
        and bare ids; ``#tag`` suffixes are ignored.  An empty remainder means
        "the default model".  Ambiguous or unknown names return ``None``.
        """
        raw = str(name or "").strip()
        if raw in (III_ROOT, "iii"):
            raw = ""
        else:
            for prefix in (III_PREFIX, "iii/", "opencode/", "oc/"):
                if raw.startswith(prefix):
                    raw = raw[len(prefix):]
                    break
        raw = raw.split("#", 1)[0].strip()
        models = self.models()
        if not raw:
            return self.default_id()
        for model in models:
            if model.id == raw:
                return model.id
        for model in models:
            if model.id.endswith(raw) or raw.endswith(model.id):
                return model.id
        return None

    def fuzzy_id(self, name: str) -> str | None:
        """Best-effort match for a stale or abbreviated model id.

        Used by the standalone relay so combos that still mention a removed
        model name keep working (e.g. ``deepseek-v4.1-flash-1214-free`` ->
        ``deepseek-v4.1-flash-free``).  Requires at least two shared name
        tokens (or the same model family) to avoid matching unrelated models.
        """
        raw = str(name or "").strip()
        for prefix in (III_PREFIX, "iii/", "opencode/", "oc/"):
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
                break
        raw = raw.split("#", 1)[0].strip().lower()
        if not raw:
            return None
        stop = {"free", "latest", "chat", "model", "v1", "v2"}
        tokens = [t for t in re.split(r"[^a-z0-9]+", raw) if t and t not in stop]
        if not tokens:
            return None
        best: str | None = None
        best_score = 0
        for model in self.models():
            mtokens = [t for t in re.split(r"[^a-z0-9]+", model.id.lower()) if t and t not in stop]
            if not mtokens:
                continue
            shared = set(tokens) & set(mtokens)
            if mtokens[0] != tokens[0] and len(shared) < 2:
                continue
            score = len(shared) * 10
            if mtokens[0] == tokens[0]:
                score += 15
            score -= abs(len(tokens) - len(mtokens))
            if score > best_score:
                best_score = score
                best = model.id
        return best if best_score >= 20 else None

    def default_id(self) -> str | None:
        cfg = self.config_loader()
        models = self.models()
        ids = [m.id for m in models]
        if not ids:
            return None
        wanted = (cfg.default_model or "").strip()
        if wanted:
            if wanted in ids:
                return wanted
            for mid in ids:
                if mid.endswith(wanted) or wanted.endswith(mid):
                    return mid
        for pref in PREFERRED_DEFAULT_MODELS:
            if pref in ids:
                return pref
        return ids[0]

    # ------------------------------------------------------------- refresh
    async def ensure_loaded(self) -> None:
        if self.has_cache():
            return
        try:
            await self.refresh(force=False)
        except Exception:
            pass

    async def refresh_if_stale(self) -> bool:
        cache = self.load_cache()
        fetched = float(cache.get("fetched_at") or 0)
        ttl = float(self.config_loader().models_ttl_s or 1800)
        if fetched and (time.time() - fetched) < ttl:
            return False
        return await self.refresh(force=False)

    async def refresh(self, force: bool = False) -> bool:
        """Fetch the live catalog; returns True when the feed was read."""
        async with self._lock:
            cfg = self.config_loader()
            started = time.time()
            cache = self.load_cache()
            fetched = float(cache.get("fetched_at") or 0)
            if not force and fetched and (time.time() - fetched) < float(cfg.models_ttl_s or 1800) and cache.get("models"):
                return True
            # 1. Upstream feed
            candidates: list[IiiModel] | None
            try:
                payload = await self.fetcher(cfg.models_url)
                candidates = parse_free_models(payload)
                if not candidates:
                    raise IiiError("model feed listed no free chat models")
                self.last_refresh_error = ""
            except Exception as exc:
                candidates = None
                self.last_refresh_error = f"{exc.__class__.__name__}: {exc}"[:200]
            # 2. Optional CLI verification: the feed stays authoritative unless
            #    the operator explicitly opts into intersecting with the CLI.
            cli_models: list[str] = []
            cli_checked_at = 0.0
            if cfg.verify_cli_models:
                try:
                    listed = await self.cli_lister(cfg)
                except Exception:
                    listed = None
                if listed:
                    cli_models = listed
                    cli_checked_at = time.time()
            self.last_refresh_s = time.time() - started
            if candidates is None:
                # Offline: keep the previous cache untouched.
                return False
            cli_set = set(cli_models) if (cfg.verify_cli_models and cli_models) else None
            selected: list[IiiModel] = []
            seen: set[str] = set()
            for model in candidates:
                if cli_set is not None and model.id not in cli_set:
                    continue
                if model.id not in seen:
                    selected.append(model)
                    seen.add(model.id)
            # Pinned models can add entries the feed/cli did not report.
            for raw_id in cfg.pinned_models:
                mid = raw_id.strip()
                for prefix in (III_PREFIX, "iii/", "opencode/"):
                    if mid.startswith(prefix):
                        mid = mid[len(prefix):]
                mid = mid.split("#", 1)[0]
                if mid and mid not in seen:
                    match = next((m for m in candidates if m.id == mid), None)
                    selected.append(match or IiiModel(id=mid, name=mid, source="pinned"))
                    seen.add(mid)
            # Keep the manual default visible even if filtered out.
            data = {
                "fetched_at": time.time(),
                "source": cfg.models_url,
                "candidates": len(candidates),
                "cli_checked_at": cli_checked_at or None,
                "cli_models": cli_models,
                "models": [m.to_dict() for m in selected],
            }
            self._write_cache(data)
            return True


# ------------------------------------------------------------------ prompt
IMAGE_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}
MAX_IMAGE_ATTACHMENTS = 8
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_POSITIONAL_PROMPT_CHARS = 24000


def extract_image_urls(messages: Any) -> list[str]:
    """Collect ``image_url`` values from OpenAI-style message content."""
    urls: list[str] = []
    for msg in messages if isinstance(messages, list) else []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image = part.get("image_url")
            if isinstance(image, dict):
                image = image.get("url")
            if isinstance(image, str) and image.strip():
                urls.append(image.strip())
                if len(urls) >= MAX_IMAGE_ATTACHMENTS:
                    return urls
    return urls


@dataclass
class PreparedAttachments:
    paths: list[str] = field(default_factory=list)
    temp_dir: str = ""
    notes: list[str] = field(default_factory=list)

    def cleanup(self) -> None:
        if self.temp_dir:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = ""
            self.paths = []


def _download_image(url: str, timeout: float = 15.0) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        data = resp.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image is too large")
    return data, ctype


def _image_ext(url: str, content_type: str = "") -> str:
    ext = IMAGE_MIME_EXT.get(content_type or "")
    if ext:
        return ext
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".png"


async def prepare_attachments(messages: Any) -> PreparedAttachments:
    """Materialise image parts as temporary files for the CLI ``--file`` flag."""
    prepared = PreparedAttachments()
    urls = extract_image_urls(messages)
    if not urls:
        return prepared
    try:
        prepared.temp_dir = tempfile.mkdtemp(prefix="grt-iii-att-")
    except OSError as exc:
        prepared.notes.append(f"[attachments unavailable: {exc.__class__.__name__}]")
        return prepared
    for idx, url in enumerate(urls, 1):
        try:
            if url.startswith("data:"):
                header, _, payload = url[5:].partition(",")
                ctype = header.split(";", 1)[0].strip().lower()
                if ";base64" in header.lower():
                    raw = base64.b64decode(payload, validate=False)
                else:
                    raw = unquote(payload).encode("utf-8", "replace")
                if len(raw) > MAX_IMAGE_BYTES:
                    raise ValueError("image is too large")
                ext = IMAGE_MIME_EXT.get(ctype) or ".png"
            elif url.lower().startswith(("http://", "https://")):
                raw, ctype = await asyncio.wait_for(
                    asyncio.to_thread(_download_image, url), timeout=18.0
                )
                ext = _image_ext(url, ctype)
            else:
                raise ValueError("unsupported image URL")
            if not raw:
                raise ValueError("empty image")
            path = Path(prepared.temp_dir) / f"image-{idx}{ext}"
            path.write_bytes(raw)
            prepared.paths.append(str(path))
        except Exception as exc:
            prepared.notes.append(f"[image #{idx} could not be loaded: {exc.__class__.__name__}]")
    return prepared


def normalize_tools(tools: Any) -> list[dict[str, Any]]:
    """Normalise OpenAI/Anthropic function tool definitions to plain specs."""
    specs: list[dict[str, Any]] = []
    for item in tools if isinstance(tools, list) else []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        specs.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "parameters": params,
        })
    return specs


def tool_choice_mode(payload: dict[str, Any], specs: list[dict[str, Any]]) -> tuple[str, str]:
    """Return ``(mode, forced_name)``; mode is none/auto/required/forced."""
    choice = payload.get("tool_choice") if isinstance(payload, dict) else None
    if not specs:
        return "none", ""
    if isinstance(choice, str):
        low = choice.strip().lower()
        if low == "none":
            return "none", ""
        if low in ("required", "any"):
            return "required", ""
        if low in specs_names(specs):
            return "forced", low
        return "auto", ""
    if isinstance(choice, dict):
        kind = str(choice.get("type") or "").lower()
        if kind == "none":
            return "none", ""
        if kind in ("any", "required"):
            return "required", ""
        fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
        name = str(fn.get("name") or choice.get("name") or "").strip()
        if name and name in specs_names(specs):
            return "forced", name
    return "auto", ""


def specs_names(specs: list[dict[str, Any]]) -> set[str]:
    return {str(s.get("name") or "") for s in specs}


def build_prompt(
    messages: Any,
    tools: Any = None,
    tool_choice: Any = None,
    options: Any = None,
) -> str:
    """Fold an OpenAI-style message list into the single task the CLI takes.

    Supports assistant ``tool_calls`` / ``tool`` result messages, image
    attachment markers, and a prompt-based function-calling shim for caller
    provided tools.  ``temperature``/``max_tokens``/``stop`` have no CLI flags,
    so they become soft generation hints when present.
    """
    specs = normalize_tools(tools)
    mode, forced = tool_choice_mode({"tool_choice": tool_choice}, specs)
    system: list[str] = []
    turns: list[tuple[str, str]] = []
    image_no = 0
    for msg in messages if isinstance(messages, list) else []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").lower()
        content = msg.get("content")
        if isinstance(content, list):
            bits: list[str] = []
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        bits.append(str(part.get("text") or ""))
                    elif part.get("type") == "image_url":
                        image_no += 1
                        bits.append(f"[image #{image_no}]")
                    elif part.get("type") == "image":
                        image_no += 1
                        bits.append(f"[image #{image_no}]")
                else:
                    bits.append(str(part))
            content = "\n".join(b for b in bits if b)
        if not isinstance(content, str):
            try:
                content = json.dumps(content, ensure_ascii=False)
            except Exception:
                content = str(content)
        if role in ("system", "developer"):
            system.append(content)
        elif role == "tool":
            label = str(msg.get("name") or msg.get("tool_call_id") or "").strip()
            turns.append((f"TOOL_RESULT({label})" if label else "TOOL_RESULT", content))
        elif role == "assistant":
            calls_text = ""
            calls = msg.get("tool_calls")
            if isinstance(calls, list) and calls:
                rendered: list[dict[str, Any]] = []
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") if isinstance(call.get("function"), dict) else call
                    name = str(fn.get("name") or "").strip()
                    if not name:
                        continue
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception:
                            pass
                    rendered.append({"name": name, "arguments": args if args is not None else {}})
                if rendered:
                    calls_text = "ASSISTANT tool_calls: " + json.dumps(rendered, ensure_ascii=False, separators=(",", ":"))
            body = "\n".join(x for x in (content.strip(), calls_text) if x)
            turns.append(("ASSISTANT", body))
        else:
            turns.append(("USER", content))
    out: list[str] = []
    if system:
        out.append("SYSTEM INSTRUCTIONS:\n" + "\n\n".join(system))
    if specs and mode != "none":
        compact = json.dumps(specs, ensure_ascii=False, separators=(",", ":"))
        rule = (
            "TOOLS AVAILABLE (OpenAI function calling):\n" + compact + "\n\n"
            "TOOL CALL PROTOCOL:\n"
            "- Do NOT use your own built-in shell, file, edit or search tools for this request.\n"
            "- If you need to call one or more caller tools, reply with ONLY one JSON object:\n"
            "  {\"tool_calls\":[{\"name\":\"<tool name>\",\"arguments\":{...}}]}\n"
            "- \"arguments\" must be a JSON object matching that tool's parameters schema.\n"
            "- If no tool is needed, answer normally as plain text without wrapper JSON."
        )
        if mode == "forced" and forced:
            rule += f"\n- You MUST call the tool \"{forced}\" now."
        elif mode == "required":
            rule += "\n- You MUST call at least one of the available tools now."
        out.append(rule)
    if image_no:
        out.append(
            f"The user attached {image_no} image(s) as files; look at the attachments and use the "
            "[image #N] markers to map them to the message order."
        )
    opts = options if isinstance(options, dict) else {}
    hints: list[str] = []
    max_tokens = opts.get("max_tokens") or opts.get("max_completion_tokens")
    if max_tokens is not None:
        try:
            mt = int(max_tokens)
            if mt > 0:
                hints.append(f"Keep the final answer under roughly {mt} tokens.")
        except (TypeError, ValueError):
            pass
    temp = opts.get("temperature")
    if temp is not None:
        try:
            tv = float(temp)
            if tv <= 0.3:
                hints.append("Be deterministic, literal and factual.")
            elif tv >= 1.2:
                hints.append("Be creative and varied.")
        except (TypeError, ValueError):
            pass
    stop = opts.get("stop")
    if isinstance(stop, str):
        stop = [stop]
    if isinstance(stop, list) and stop:
        seqs = [str(s) for s in stop if isinstance(s, str) and s][:8]
        if seqs:
            hints.append("Never continue past any of these stop sequences: " + json.dumps(seqs, ensure_ascii=False))
    if hints:
        out.append("GENERATION HINTS:\n" + "\n".join(hints))
    for role, content in turns:
        out.append(f"{role}:\n{content}")
    out.append(FALLBACK_DIRECTIVES)
    return "\n\n".join(out)


def build_command(cfg: IiiConfig, model_id: str, files: list[str] | None = None) -> list[str]:
    cmd = [
        cfg.cli, "run", "--standalone", "--format", "json",
        "--model", f"opencode/{model_id}", "--auto",
    ]
    for path in files or []:
        cmd.extend(["--file", str(path)])
    return cmd


# -------------------------------------------------------- tool-call parsing
def parse_tool_calls(text: str, allowed_names: set[str] | None = None) -> list[dict[str, Any]] | None:
    """Extract emulated function calls from a model reply."""
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = [raw]
    unfenced = raw
    if unfenced.startswith("```"):
        lines = unfenced.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        candidates.append("\n".join(lines).strip())
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start:end + 1])
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except Exception:
            continue
        if isinstance(obj, dict):
            if isinstance(obj.get("tool_calls"), list):
                items = obj["tool_calls"]
            elif obj.get("name") and "arguments" in obj:
                items = [obj]
            else:
                continue
        elif isinstance(obj, list):
            items = obj
        else:
            continue
        calls: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            fn = item.get("function") if isinstance(item.get("function"), dict) else item
            name = str(fn.get("name") or "").strip()
            if not name or (allowed_names and name not in allowed_names):
                continue
            args = fn.get("arguments", {})
            if isinstance(args, str):
                try:
                    json.loads(args)
                    args_str = args
                except Exception:
                    args_str = json.dumps({})
            else:
                try:
                    args_str = json.dumps(args if args is not None else {}, ensure_ascii=False, separators=(",", ":"))
                except Exception:
                    args_str = "{}"
            calls.append({
                "id": "call_" + uuid.uuid4().hex[:24],
                "type": "function",
                "function": {"name": name, "arguments": args_str},
            })
        if calls:
            return calls
    return None


def finalize_tool_completion(
    data: dict[str, Any], specs: list[dict[str, Any]], mode: str, forced: str = ""
) -> dict[str, Any]:
    """Rewrite a text completion into OpenAI ``tool_calls`` when applicable."""
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices or not isinstance(choices[0], dict):
        return data
    choice = choices[0]
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = message.get("content")
    if not isinstance(content, str):
        return data
    calls = parse_tool_calls(content, specs_names(specs))
    if not calls:
        return data
    if mode == "forced" and forced:
        matching = [c for c in calls if c["function"]["name"] == forced]
        if not matching:
            return data
        calls = matching
    message["content"] = None
    message["tool_calls"] = calls
    choice["finish_reason"] = "tool_calls"
    return data


async def completion_to_sse(data: dict[str, Any]) -> AsyncIterator[bytes]:
    """Render a buffered chat completion as OpenAI chat.completion.chunk SSE."""
    completion_id = str(data.get("id") or ("chatcmpl-" + uuid.uuid4().hex[:24]))
    model = str(data.get("model") or "")
    created = int(data.get("created") or time.time())
    choices = data.get("choices") if isinstance(data.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}

    def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
        obj = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return f"data: {json.dumps(obj, separators=(',', ':'), ensure_ascii=False)}\n\n".encode("utf-8")

    yield chunk({"role": "assistant", "content": ""})
    tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
    if tool_calls:
        for index, call in enumerate(tool_calls):
            yield chunk({"tool_calls": [{
                "index": index,
                "id": call.get("id"),
                "type": call.get("type") or "function",
                "function": call.get("function") or {},
            }]})
    else:
        content = message.get("content")
        if isinstance(content, str) and content:
            yield chunk({"content": content})
    finish = str(choice.get("finish_reason") or ("tool_calls" if tool_calls else "stop"))
    yield chunk({}, finish)
    yield b"data: [DONE]\n\n"


def build_env(cfg: IiiConfig, proxy: str | None) -> dict[str, str]:
    env = dict(os.environ)
    env["USERPROFILE"] = cfg.profile
    env["HOME"] = cfg.profile
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    if proxy:
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
        env["ALL_PROXY"] = proxy
    else:
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
            env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


def _route_key(proxy: str | None) -> str:
    return proxy or "direct"


def _kill(proc: asyncio.subprocess.Process) -> None:
    try:
        if proc.returncode is None:
            proc.kill()
    except Exception:
        pass


# ------------------------------------------------------- direct HTTP transport
def direct_chat_url(cfg: IiiConfig) -> str:
    """Upstream chat-completions URL derived from the configured model feed."""
    url = str(getattr(cfg, "models_url", "") or "").strip()
    if url.endswith("/models"):
        return url[: -len("/models")] + "/chat/completions"
    return DEFAULT_CHAT_URL


_SSL_CONTEXT: ssl.SSLContext | None = None


def _ssl_context() -> ssl.SSLContext:
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


def _proxy_parts(proxy: str) -> tuple[str, str, int, str, str]:
    """Parse ``http://``/``socks5://``/``socks4://`` proxy URLs."""
    normalized = normalize_exit(proxy)
    parts = urlsplit(normalized)
    scheme = parts.scheme.lower()
    if scheme in ("socks5h", "socks5", "socks"):
        kind, default_port = "socks5", 1080
    elif scheme in ("socks4a", "socks4"):
        kind, default_port = "socks4", 1080
    elif scheme == "http":
        kind, default_port = "http", 8080
    else:
        raise ValueError(f"unsupported proxy scheme: {scheme or '?'}")
    host = str(parts.hostname or "")
    if not host:
        raise ValueError("proxy URL has no host")
    try:
        port = int(parts.port or default_port)
    except ValueError:
        raise ValueError("proxy URL has an invalid port") from None
    user = unquote(parts.username or "")
    password = unquote(parts.password or "")
    return kind, host, port, user, password


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise OSError("proxy closed the connection during handshake")
        buf.extend(chunk)
    return bytes(buf)


_SOCKS5_REPLY_ERRORS = {
    1: "general SOCKS server failure",
    2: "connection not allowed by ruleset",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}


def _socks5_handshake(sock: socket.socket, host: str, port: int, user: str, password: str) -> None:
    with_auth = bool(user or password)
    methods = b"\x00\x02" if with_auth else b"\x00"
    sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
    reply = _recv_exact(sock, 2)
    if reply[0] != 5:
        raise OSError("invalid SOCKS5 greeting reply")
    method = reply[1]
    if method == 0xFF:
        raise OSError("SOCKS5 proxy rejected all authentication methods")
    if method == 2:
        if not with_auth:
            raise OSError("SOCKS5 proxy requested username/password authentication")
        user_b = user.encode("utf-8")
        pass_b = password.encode("utf-8")
        if len(user_b) > 255 or len(pass_b) > 255:
            raise OSError("SOCKS5 credentials are too long")
        sock.sendall(b"\x01" + bytes([len(user_b)]) + user_b + bytes([len(pass_b)]) + pass_b)
        auth_reply = _recv_exact(sock, 2)
        if auth_reply[1] != 0:
            raise OSError("SOCKS5 authentication failed")
    elif method != 0:
        raise OSError(f"SOCKS5 proxy selected unsupported auth method {method}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        host_b = host.encode("idna")
        if len(host_b) > 255:
            raise OSError("target hostname is too long for SOCKS5") from None
        address = b"\x03" + bytes([len(host_b)]) + host_b
    else:
        if ip.version == 4:
            address = b"\x01" + ip.packed
        else:
            address = b"\x04" + ip.packed
    sock.sendall(b"\x05\x01\x00" + address + int(port).to_bytes(2, "big"))
    head = _recv_exact(sock, 4)
    if head[0] != 5:
        raise OSError("invalid SOCKS5 connect reply")
    if head[1] != 0:
        reason = _SOCKS5_REPLY_ERRORS.get(head[1], f"error {head[1]}")
        raise OSError(f"SOCKS5 connect failed: {reason}")
    atyp = head[3]
    if atyp == 1:
        _recv_exact(sock, 4)
    elif atyp == 4:
        _recv_exact(sock, 16)
    elif atyp == 3:
        length = _recv_exact(sock, 1)[0]
        _recv_exact(sock, length)
    else:
        raise OSError(f"SOCKS5 reply has invalid address type {atyp}")
    _recv_exact(sock, 2)


def _socks4_handshake(sock: socket.socket, host: str, port: int, user: str) -> None:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.version != 4:
            raise OSError("SOCKS4 does not support IPv6 targets")
        address = ip.packed
        suffix = b""
    else:
        # SOCKS4a: 0.0.0.1 + hostname resolved by the proxy.
        address = b"\x00\x00\x00\x01"
        suffix = host.encode("idna") + b"\x00"
    sock.sendall(b"\x04\x01" + int(port).to_bytes(2, "big") + address + user.encode("utf-8") + b"\x00" + suffix)
    reply = _recv_exact(sock, 8)
    if reply[0] != 0 or reply[1] != 0x5A:
        raise OSError(f"SOCKS4 connect failed (code {reply[1]})")


def _socks_connect(
    proxy_parts: tuple[str, str, int, str, str], host: str, port: int, timeout: float,
) -> socket.socket:
    kind, phost, pport, user, password = proxy_parts
    sock = socket.create_connection((phost, pport), timeout=timeout)
    try:
        sock.settimeout(timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        if kind == "socks5":
            _socks5_handshake(sock, host, port, user, password)
        elif kind == "socks4":
            _socks4_handshake(sock, host, port, user)
        else:
            raise OSError(f"unsupported SOCKS proxy kind: {kind}")
        return sock
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise


class _SocksHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, *, proxy_parts: tuple[str, str, int, str, str], timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._proxy_parts = proxy_parts

    def connect(self) -> None:
        self.sock = _socks_connect(self._proxy_parts, self.host, self.port, self.timeout)


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self, host: str, port: int, *, proxy_parts: tuple[str, str, int, str, str],
        timeout: float, context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._proxy_parts = proxy_parts

    def connect(self) -> None:
        raw = _socks_connect(self._proxy_parts, self.host, self.port, self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            try:
                raw.close()
            except OSError:
                pass
            raise


def _direct_connection(url: str, proxy: str | None, timeout: float) -> tuple[Any, str, dict[str, str]]:
    """Build an HTTP(S) connection and request target for direct or proxy route.

    Uses ``http.client`` + ``socket`` only, so the standalone relay stays on
    the standard library.  ``proxy=None`` is strictly direct: ambient
    ``HTTP(S)_PROXY`` environment variables are never consulted.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported upstream URL scheme: {scheme or '?'}")
    host = str(parts.hostname or "")
    if not host:
        raise ValueError("upstream URL has no host")
    try:
        port = int(parts.port or (443 if scheme == "https" else 80))
    except ValueError:
        raise ValueError("upstream URL has an invalid port") from None
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    extra_headers: dict[str, str] = {}
    if not proxy:
        if scheme == "https":
            conn: Any = http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_context())
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, target, extra_headers

    kind, phost, pport, user, password = _proxy_parts(proxy)
    if kind == "http":
        auth = ""
        if user or password:
            token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
            auth = "Basic " + token
        if scheme == "https":
            conn = http.client.HTTPSConnection(phost, pport, timeout=timeout, context=_ssl_context())
            if auth:
                conn.set_tunnel(host, port, headers={"Proxy-Authorization": auth})
            else:
                conn.set_tunnel(host, port)
            return conn, target, extra_headers
        # Plain HTTP through an HTTP proxy uses absolute-form requests, and
        # Host must name the upstream rather than the proxy.
        extra_headers["Host"] = parts.netloc.rsplit("@", 1)[-1]
        if auth:
            extra_headers["Proxy-Authorization"] = auth
        return http.client.HTTPConnection(phost, pport, timeout=timeout), url, extra_headers

    proxy_parts = (kind, phost, pport, user, password)
    if scheme == "https":
        conn = _SocksHTTPSConnection(
            host, port, proxy_parts=proxy_parts, timeout=timeout, context=_ssl_context(),
        )
    else:
        conn = _SocksHTTPConnection(host, port, proxy_parts=proxy_parts, timeout=timeout)
    return conn, target, extra_headers


def _close_connection(conn: Any) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _sanitize_upstream_headers(headers: dict[str, str]) -> dict[str, str]:
    """Drop forwarding/proxy headers before a request leaves gretong."""
    clean: dict[str, str] = {}
    for key, value in (headers or {}).items():
        name = str(key or "").strip()
        if not name or name.lower() in _STRIPPED_UPSTREAM_HEADERS:
            continue
        clean[name] = str(value)
    return clean


def _direct_headers(
    cfg: IiiConfig, stream: bool, identity: int = 0, *, for_curl: bool = False,
    token: str | None = None, opencode_identity: bool = True,
) -> dict[str, str]:
    """Headers for one upstream attempt with rotating browser-like identity.

    The direct bridge never forwards caller headers, so forwarding headers
    cannot leak by construction; ``_sanitize_upstream_headers`` is a final
    guard for anything added here or by future transports.  Per-IP fallback
    providers pass their own ``token`` (empty = no Authorization header at
    all, for keyless endpoints) and disable the opencode client marker.
    """
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    if token is None:
        headers["Authorization"] = "Bearer public"
    elif token:
        headers["Authorization"] = f"Bearer {token}"
    if opencode_identity:
        headers["x-opencode-client"] = "cli"
    if for_curl:
        # curl-impersonate supplies a complete browser header set (including
        # its own User-Agent) for the chosen profile.  Only override the UA
        # when the operator explicitly configured one.
        if cfg.direct_user_agent:
            headers["User-Agent"] = cfg.direct_user_agent
    else:
        headers["User-Agent"] = cfg.direct_user_agent or DIRECT_USER_AGENT
    if getattr(cfg, "rotate_headers", True) and not for_curl:
        headers.update(_HEADER_IDENTITIES[identity % len(_HEADER_IDENTITIES)])
    return _sanitize_upstream_headers(headers)


# ------------------------------------------- optional curl-impersonate
def curl_impersonate_path(cfg: IiiConfig) -> Path | None:
    """Resolve the optional curl-impersonate binary (``""``/off by default)."""
    raw = str(getattr(cfg, "curl_impersonate", "") or "").strip()
    if not raw:
        return None
    if raw.lower() in ("auto", "1", "true", "on", "yes", "bundled"):
        candidates: list[Path] = []
        envp = os.environ.get("CURL_IMPERSONATE", "").strip()
        if envp:
            candidates.append(Path(envp).expanduser())
        for name in ("curl-impersonate", "curl-impersonate.exe"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
        if sys.platform.startswith("win"):
            # ``auto`` must also work from services (e.g. LocalSystem NSSM)
            # whose LOCALAPPDATA is not the desktop user that installed the
            # bundled opencode deps.  Check both the current env and the
            # desktop profile owning GRETONG_HOME.
            local_bases: list[Path] = []
            local = os.environ.get("LOCALAPPDATA", "").strip()
            if local:
                local_bases.append(Path(local))
            owner_local = home_dir().parent / "AppData" / "Local"
            if owner_local not in local_bases:
                local_bases.append(owner_local)
            for base in local_bases:
                deps = base / "Programs" / "ai.opencode.desktop" / "deps" / "impersonate"
                candidates.append(deps / "curl-impersonate.exe")
            candidates.extend([
                Path(r"C:\opencode\curl-impersonate.exe"),
                home_dir() / "curl-impersonate.exe",
            ])
        else:
            candidates.extend([
                home_dir() / "curl-impersonate",
                Path("/usr/local/bin/curl-impersonate"),
            ])
        for cand in candidates:
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue
        return None
    candidate = Path(raw).expanduser()
    try:
        if candidate.is_file():
            return candidate
    except OSError:
        pass
    found = shutil.which(raw)
    return Path(found) if found else None


def _curl_target(cfg: IiiConfig, identity: int) -> str:
    targets = [str(t).strip() for t in (cfg.curl_impersonate_targets or []) if str(t).strip()]
    if not targets:
        targets = [str(cfg.curl_impersonate_target or DEFAULT_IMPERSONATE_TARGET).strip() or DEFAULT_IMPERSONATE_TARGET]
    if getattr(cfg, "rotate_headers", True) and len(targets) > 1:
        return targets[identity % len(targets)]
    return targets[0]


def _curl_proxy_args(proxy: str | None) -> list[str]:
    if not proxy:
        return ["--noproxy", "*"]
    kind, host, port, user, password = _proxy_parts(proxy)
    scheme = {"http": "http", "socks5": "socks5h", "socks4": "socks4a"}.get(kind, kind)
    auth = ""
    if user or password:
        auth = f"{quote(user, safe='')}:{quote(password, safe='')}@"
    host_text = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return ["--proxy", f"{scheme}://{auth}{host_text}:{port}"]


def _curl_argv(
    cfg: IiiConfig, exe: Path, proxy: str | None, stream: bool, identity: int,
    *, url: str | None = None, timeout_s: float | None = None,
    token: str | None = None, opencode_identity: bool = True,
) -> list[str]:
    if exe.suffix.lower() == ".py":
        argv = [sys.executable, str(exe)]
    else:
        argv = [str(exe)]
    timeout = max(1, int(timeout_s if timeout_s is not None else (cfg.timeout_s or 300)))
    argv += [
        "--impersonate", _curl_target(cfg, identity),
        "-sS", "--compressed", "--suppress-connect-headers",
        "-D", "-", "-X", "POST", url or direct_chat_url(cfg),
        "-m", str(timeout), "--connect-timeout", str(min(15, timeout)),
    ]
    if stream:
        argv.append("-N")
    argv += ["-H", "Expect:"]
    headers = _direct_headers(
        cfg, stream, identity, for_curl=True,
        token=token, opencode_identity=opencode_identity,
    )
    for key, value in headers.items():
        argv += ["-H", f"{key}: {value}"]
    argv += ["--data-binary", "@-", *_curl_proxy_args(proxy)]
    return argv


def _split_curl_headers(raw: bytes) -> tuple[int, Any, bytes]:
    """Split curl ``-D -`` output into ``(status, headers, body)``."""
    data = bytes(raw or b"")
    while True:
        crlf = data.find(b"\r\n\r\n")
        lf = data.find(b"\n\n")
        if crlf < 0 and lf < 0:
            return 0, http.client.HTTPMessage(), data
        if crlf >= 0 and (lf < 0 or crlf < lf):
            head, body = data[:crlf], data[crlf + 4:]
        else:
            head, body = data[:lf], data[lf + 2:]
        lines = head.replace(b"\r\n", b"\n").split(b"\n")
        match = re.match(r"HTTP/\S+\s+(\d{3})", lines[0].decode("latin-1", "replace")) if lines else None
        if not match:
            return 0, http.client.HTTPMessage(), data
        status = int(match.group(1))
        if 100 <= status < 200:
            data = body
            continue
        header_bytes = b"\n".join(lines[1:]) + b"\r\n\r\n"
        headers = http.client.parse_headers(io.BytesIO(header_bytes))
        return status, headers, body


def _curl_error_text(returncode: int, stderr: bytes | str) -> str:
    if isinstance(stderr, (bytes, bytearray)):
        text = bytes(stderr).decode("utf-8", "replace").strip()
    else:
        text = str(stderr or "").strip()
    return f"curl-impersonate: {text[:300] or f'exit code {returncode}'}"


def _direct_post_json_curl(
    cfg: IiiConfig, exe: Path, body_bytes: bytes, proxy: str | None, identity: int,
    *, url: str | None = None, timeout_s: float | None = None,
    token: str | None = None, opencode_identity: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    argv = _curl_argv(
        cfg, exe, proxy, False, identity,
        url=url, timeout_s=timeout_s, token=token, opencode_identity=opencode_identity,
    )
    timeout = float(timeout_s if timeout_s is not None else (cfg.timeout_s or 300)) + 5.0
    try:
        proc = subprocess.run(argv, input=body_bytes, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"timeout after {cfg.timeout_s}s"
    except Exception as err:
        return None, f"{err.__class__.__name__}: {str(err)[:250]}"
    status, headers, body = _split_curl_headers(proc.stdout)
    if status <= 0:
        return None, _encode_error_meta(_curl_error_text(proc.returncode, proc.stderr), kind="transport")
    if status < 200 or status >= 300:
        return None, _http_error_text(status, headers, body[:MAX_ERROR_BODY])
    if proc.returncode != 0 and not body.strip():
        return None, _encode_error_meta(_curl_error_text(proc.returncode, proc.stderr), kind="transport")
    return _parse_direct_json_response(body, status)


def _retry_after_header_seconds(headers: Any) -> float | None:
    try:
        raw = headers.get("Retry-After") if headers is not None else None
    except Exception:
        raw = None
    if not raw:
        return None
    text = str(raw).strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            from datetime import timezone
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, when.timestamp() - time.time())
    except Exception:
        return None


def _http_error_text(status: Any, headers: Any, raw_body: Any) -> str:
    """Build an engine error string (with quota/status metadata) from an HTTP error."""
    try:
        text = raw_body.decode("utf-8", "replace") if isinstance(raw_body, (bytes, bytearray)) else str(raw_body or "")
    except Exception:
        text = ""
    message = ""
    kind = ""
    retry_ms: float | None = None
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or err.get("type") or "")
            kind = str(err.get("type") or err.get("code") or "")
            for key in ("retryAfterMs", "retry_after_ms"):
                if err.get(key) is not None:
                    try:
                        retry_ms = float(err.get(key))
                    except (TypeError, ValueError):
                        pass
                    break
        elif isinstance(err, str):
            message = err
        if not message:
            message = str(data.get("message") or data.get("detail") or "")
        if retry_ms is None:
            for key in ("retryAfterMs", "retry_after_ms"):
                if data.get(key) is not None:
                    try:
                        retry_ms = float(data.get(key))
                    except (TypeError, ValueError):
                        pass
                    break
    if not message:
        message = " ".join(text.split())[:300] or f"HTTP {status}"
    header_s = _retry_after_header_seconds(headers)
    if header_s is not None and header_s > 0:
        header_ms = header_s * 1000.0
        retry_ms = max(retry_ms or 0.0, header_ms) or None
    low_kind = kind.lower()
    low_text = text.lower()
    if not kind and (status == 429 or "freeusagelimiterror" in low_text or "free usage limit" in low_text):
        kind = "free-limit"
    elif any(token in low_kind for token in ("freelimit", "free-limit", "free_usage")):
        kind = "free-limit"
    elif any(token in low_kind for token in ("ratelimit", "rate-limit", "rate_limit", "quota")):
        kind = "rate-limit"
    return _encode_error_meta(message, status=status, retry_after_ms=retry_ms, kind=kind)


def _direct_body(payload: dict[str, Any], model_id: str, stream: bool) -> dict[str, Any]:
    """Forward the caller's OpenAI request verbatim, only pinning model/stream.

    Nothing from the local machine is added: no workspace path, no agent
    prompt, no tool definitions beyond what the caller sent, no CLI session.
    """
    body = dict(payload or {})
    body["model"] = model_id
    body["stream"] = bool(stream)
    if stream:
        if body.get("stream_options") is None:
            body["stream_options"] = {"include_usage": True}
    else:
        body.pop("stream_options", None)
    if not isinstance(body.get("messages"), list):
        body["messages"] = []
    return body


def _parse_direct_json_response(raw: bytes, status: int) -> tuple[dict[str, Any] | None, str]:
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None, _encode_error_meta("upstream returned invalid JSON", status=status, kind="invalid-response")
    if not isinstance(data, dict):
        return None, _encode_error_meta("upstream returned invalid JSON", status=status, kind="invalid-response")
    if data.get("error") and not data.get("choices"):
        return None, _http_error_text(status, None, raw)
    if not isinstance(data.get("choices"), list):
        return None, _encode_error_meta("upstream returned no choices", status=status, kind="invalid-response")
    return data, ""


def _read_http_response_body(
    conn: Any, resp: Any, deadline: float, limit: int | None = None,
) -> bytes:
    """Read a response body while enforcing a *total* wall-clock deadline.

    ``http.client`` socket timeouts apply per recv(), so a server trickling one
    byte at a time could keep a worker thread alive far beyond ``timeout_s``.
    Re-arming the socket timeout and checking the monotonic deadline around
    every bounded read closes that hole.
    """
    parts: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("upstream response exceeded the total deadline")
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.settimeout(max(0.05, remaining))
            except Exception:
                pass
        want = 65536
        if limit is not None:
            want = min(want, max(1, limit - total))
        # ``read1`` returns after at most one underlying recv, so the deadline
        # is re-checked between reads even for chunked/trickling responses.
        reader = getattr(resp, "read1", None) or resp.read
        chunk = reader(want)
        if not chunk:
            break
        parts.append(chunk)
        total += len(chunk)
        if limit is not None and total >= limit:
            break
    return b"".join(parts)


def _read_sse_line(stream: Any, max_bytes: int = 1024 * 1024) -> bytes:
    """Read one newline-terminated line, discarding oversized lines.

    A hostile or broken upstream cannot make the worker thread buffer an
    unbounded line.  An oversized line is dropped up to its newline and
    reported as an SSE comment so callers keep reading.
    """
    parts: list[bytes] = []
    total = 0
    while True:
        chunk = stream.readline(65536)
        if not chunk:
            return b"".join(parts)
        total += len(chunk)
        if total > max_bytes:
            if chunk.endswith(b"\n"):
                return b": oversized line\n"
            # Drain the rest of this oversized line without buffering it.
            while True:
                more = stream.readline(65536)
                if not more or more.endswith(b"\n"):
                    break
            return b": oversized line\n"
        parts.append(chunk)
        if chunk.endswith(b"\n"):
            return b"".join(parts)


def _post_json_sync_at(
    cfg: IiiConfig, url: str, body_bytes: bytes, proxy: str | None,
    identity: int = 0, *, timeout_s: float | None = None,
    token: str | None = None, opencode_identity: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """POST JSON to an arbitrary OpenAI-compatible URL through ``proxy``.

    The opencode.ai transport uses this with the default URL and the usual
    ``Bearer public`` identity; per-IP fallback providers pass their own URL
    and (optional) token instead, so their quota is metered per source IP
    without leaking opencode's client identity headers.
    """
    exe = curl_impersonate_path(cfg)
    if exe is not None:
        return _direct_post_json_curl(
            cfg, exe, body_bytes, proxy, identity,
            url=url, timeout_s=timeout_s, token=token,
            opencode_identity=opencode_identity,
        )
    conn: Any = None
    timeout = max(1.0, float(timeout_s if timeout_s is not None else cfg.timeout_s))
    deadline = time.monotonic() + timeout
    try:
        conn, target, extra_headers = _direct_connection(url, proxy, timeout)
        headers = _direct_headers(
            cfg, stream=False, identity=identity,
            token=token, opencode_identity=opencode_identity,
        )
        headers.update(extra_headers)
        conn.request("POST", target, body=body_bytes, headers=headers)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("upstream response exceeded the total deadline")
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.settimeout(remaining)
            except Exception:
                pass
        resp = conn.getresponse()
        status = int(getattr(resp, "status", 200) or 200)
        if status < 200 or status >= 300:
            raw = _read_http_response_body(conn, resp, deadline, limit=MAX_ERROR_BODY)
            return None, _http_error_text(status, resp.headers, raw)
        raw = _read_http_response_body(conn, resp, deadline)
    except (TimeoutError, socket.timeout):
        return None, f"timeout after {timeout:.0f}s"
    except Exception as err:
        return None, f"{err.__class__.__name__}: {str(err)[:250]}"
    finally:
        _close_connection(conn)
    return _parse_direct_json_response(raw, status)


def _direct_post_json_sync(
    cfg: IiiConfig, body_bytes: bytes, proxy: str | None, identity: int = 0,
) -> tuple[dict[str, Any] | None, str]:
    return _post_json_sync_at(cfg, direct_chat_url(cfg), body_bytes, proxy, identity)


def _direct_message_text(data: dict[str, Any] | None) -> str:
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return str(content or "")


def _sse_json(payload: dict[str, Any]) -> bytes:
    return ("data: " + json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n\n").encode("utf-8")


class _CleanupStream:
    """Async chunk iterator whose cleanup always runs on ``aclose``.

    ``aclose`` on a never-started async generator does not execute its
    ``finally`` block, so semaphores, stats and upstream sessions owned by a
    stream are released through an explicit callback instead.
    """

    def __init__(
        self, gen: AsyncIterator[bytes], cleanup: Callable[[], Awaitable[Any]],
    ) -> None:
        self._gen = gen
        self._cleanup = cleanup
        self._closed = False

    def __aiter__(self) -> "_CleanupStream":
        return self

    async def __anext__(self) -> bytes:
        if self._closed:
            raise StopAsyncIteration
        try:
            return await self._gen.__anext__()
        except StopAsyncIteration:
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._gen.aclose()
        except Exception:
            pass
        try:
            await self._cleanup()
        except Exception:
            pass


def _is_client_error_text(text: str) -> bool:
    """Request-shape errors (bad payload/model) should not cool down a route."""
    status = _parse_error_meta(text).get("status", "")
    return status in ("400", "404", "413", "422")


def _is_failover_error(error: str) -> bool:
    """True when another exit should be tried (407/5xx/429/transport errors)."""
    text = str(error or "")
    if not text or _is_client_error_text(text):
        return False
    try:
        status = int(_parse_error_meta(text).get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    return status == 0 or status in FAILOVER_STATUSES or status >= 500


_ROTATE_TRANSPORT_ERRORS = (
    "socks5 connect failed", "socks4 connect failed",
    "connection refused", "connection reset", "connection was reset", "connection aborted",
    "connection timed out", "host unreachable", "network unreachable", "network is unreachable",
    "no connection could be made", "connected party did not properly respond",
    "remote end closed connection", "proxy closed the connection",
    "proxy connect aborted", "could not connect", "failed to connect", "couldn't connect",
    "recv failure", "send failure", "empty reply from server", "unexpected eof",
    "timeout after", "timed out",
)
_CURL_TRANSPORT_RE = re.compile(r"curl(?:-impersonate)?:\s*\((?:5|6|7|16|18|26|28|35|52|55|56|92|97)\)")


def _is_rotation_transport_error(error: str) -> bool:
    """True when the error means the exit route itself is unusable."""
    low = str(error or "").lower()
    return any(token in low for token in _ROTATE_TRANSPORT_ERRORS) or bool(_CURL_TRANSPORT_RE.search(low))


# ------------------------------------------------------ route rotation
def _is_tor_exit(cfg: IiiConfig, proxy: str | None) -> bool:
    """True when ``proxy`` is the configured local Tor SOCKS5 endpoint."""
    if not proxy:
        return False
    tor = normalize_exit(getattr(cfg, "tor_socks_url", "") or "")
    if not tor:
        return False
    route = normalize_exit(proxy)
    if route == tor:
        return True
    route_parts = _host_port(route)
    tor_parts = _host_port(tor)
    if (
        route_parts[1] > 0
        and route_parts == tor_parts
        and route.lower().startswith(("socks5://", "socks5h://", "socks://"))
    ):
        return True
    if getattr(cfg, "auto_egress", True):
        method = managed_method("tor")
        state_url = normalize_exit(method.get("url") or "") if method else ""
        if state_url and route == state_url:
            return True
    return False


def _tor_control_endpoint(cfg: IiiConfig, proxy: str | None) -> str:
    """Tor control endpoint usable for SIGNAL NEWNYM, or ``""``."""
    if not bool(getattr(cfg, "rotate_on_limit", True)):
        return ""
    if getattr(cfg, "transport", "direct") == "cli":
        return ""
    if not _is_tor_exit(cfg, proxy):
        return ""
    route = normalize_exit(proxy)
    tor = normalize_exit(getattr(cfg, "tor_socks_url", "") or "")
    if tor and _host_port(route)[1] > 0 and _host_port(route) == _host_port(tor):
        return str(getattr(cfg, "tor_control_url", "") or "").strip()
    if getattr(cfg, "auto_egress", True):
        method = managed_method("tor")
        if method and normalize_exit(method.get("url") or "") == route:
            return str(method.get("control") or "").strip()
    return ""


def _tor_newnym(control: str, timeout: float = 3.0) -> bool:
    """Ask Tor for fresh circuits via its control port (empty-auth only).

    Returns False on any error or if the control port requires a password or
    cookie; Tor rotation is best-effort and never blocks the caller.
    """
    host, port = _host_port(control)
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            with sock.makefile("rwb") as fh:
                def command(line: bytes) -> int:
                    fh.write(line + b"\r\n")
                    fh.flush()
                    code = 0
                    for _ in range(64):
                        raw = fh.readline(4096)
                        if not raw:
                            break
                        text = raw.decode("utf-8", "replace").strip()
                        if len(text) >= 3 and text[:3].isdigit():
                            code = int(text[:3])
                        if len(text) < 4 or text[3] == " ":
                            break
                    return code

                if command(b"AUTHENTICATE") != 250:
                    return False
                return command(b"SIGNAL NEWNYM") == 250
    except OSError:
        return False


def direct_rotate_script(cfg: IiiConfig) -> Path | None:
    """Resolve the route rotation script for the direct transport."""
    raw = (cfg.rotate_script or "").strip() or os.environ.get("GRETONG_ROTATE_SCRIPT", "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute() and not path.exists():
            candidate = home_dir() / path
            if candidate.exists():
                path = candidate
        if path.exists():
            return path
    for candidate in (
        home_dir() / "rotate.ps1",
        warp_dir() / "rotate.ps1",
        home_dir() / "rotate.sh",
        home_dir() / "rotate.py",
    ):
        if candidate.exists():
            return candidate
    return None


def _is_warp_rotate_script(script: Path) -> bool:
    try:
        return script.resolve() == (warp_dir() / "rotate.ps1").resolve()
    except OSError:
        return False


def _rotate_argv(script: Path, port: int) -> list[str]:
    suffix = script.suffix.lower()
    if suffix == ".ps1":
        return [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(script), "-PortArg", str(port),
        ]
    if suffix == ".py":
        return [sys.executable, str(script), str(port)]
    return [str(script), str(port)]


_DIRECT_STREAM_QUEUE_MAX = 64


class _DirectStreamSession:
    """One HTTPS attempt read on a worker thread, exposed as an asyncio queue.

    The queue is bounded: the worker thread blocks on a semaphore when the
    consumer is behind, so a fast upstream cannot grow memory without bound.
    """

    def __init__(
        self, cfg: IiiConfig, body_bytes: bytes, proxy: str | None, identity: int = 0,
    ) -> None:
        self.cfg = cfg
        self.body_bytes = body_bytes
        self.proxy = proxy
        self.identity = identity
        self.q: asyncio.Queue = asyncio.Queue(maxsize=_DIRECT_STREAM_QUEUE_MAX)
        self._slots = threading.BoundedSemaphore(_DIRECT_STREAM_QUEUE_MAX)
        self.resp: Any = None
        self.conn: Any = None
        self.proc: subprocess.Popen[bytes] | None = None
        self.closed = False
        self.task: asyncio.Task | None = None
        self.loop = asyncio.get_running_loop()

    def start(self) -> None:
        self.task = asyncio.create_task(asyncio.to_thread(self._run))

    def _enqueue(self, item: tuple[str, Any]) -> None:
        try:
            self.q.put_nowait(item)
        except asyncio.QueueFull:
            self._slots.release()

    def _put(self, kind: str, value: Any = None) -> None:
        # Called from the worker thread: wait for room so the SSE consumer
        # applies backpressure to the upstream socket/process.
        while not self.closed:
            if not self._slots.acquire(timeout=0.25):
                continue
            if self.closed:
                self._slots.release()
                return
            try:
                self.loop.call_soon_threadsafe(self._enqueue, (kind, value))
            except Exception:
                self._slots.release()
            return

    def release_item(self) -> None:
        """Consumer took one queue item: hand its slot back to the worker."""
        try:
            self._slots.release()
        except ValueError:
            pass

    @staticmethod
    def _read_curl_headers(stream: Any) -> tuple[int, Any]:
        """Read one final HTTP header block (skipping 1xx) from curl stdout."""
        while True:
            lines: list[bytes] = []
            while True:
                line = stream.readline()
                if not line:
                    return 0, http.client.HTTPMessage()
                if line in (b"\r\n", b"\n"):
                    if not lines:
                        continue
                    break
                lines.append(line)
            match = re.match(rb"HTTP/\S+\s+(\d{3})", lines[0])
            if not match:
                return 0, http.client.HTTPMessage()
            status = int(match.group(1))
            header_bytes = b"".join(lines[1:])
            if not header_bytes.endswith(b"\n"):
                header_bytes += b"\r\n"
            header_bytes += b"\r\n"
            headers = http.client.parse_headers(io.BytesIO(header_bytes))
            if 100 <= status < 200:
                continue
            return status, headers

    def _run_curl(self, exe: Path) -> None:
        proc: subprocess.Popen[bytes] | None = None
        try:
            argv = _curl_argv(self.cfg, exe, self.proxy, True, self.identity)
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.proc = proc
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(self.body_bytes)
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            status, headers = self._read_curl_headers(proc.stdout)
            if status <= 0:
                try:
                    _, err = proc.communicate(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        _, err = proc.communicate(timeout=5)
                    except Exception:
                        err = b""
                if not self.closed:
                    self._put("exc", _encode_error_meta(
                        _curl_error_text(proc.returncode or 0, err or b""), kind="transport",
                    ))
                return
            if status < 200 or status >= 300:
                try:
                    raw = proc.stdout.read(MAX_ERROR_BODY)
                except Exception:
                    raw = b""
                self._put("http_error", _http_error_text(status, headers, raw))
                return
            self._put("open", status)
            while not self.closed:
                raw = _read_sse_line(proc.stdout)
                if not raw:
                    break
                self._put("line", raw)
            if not self.closed:
                try:
                    err = proc.stderr.read() if proc.stderr is not None else b""
                    returncode = proc.wait(timeout=5)
                except Exception:
                    returncode, err = 0, b""
                if returncode != 0:
                    self._put("exc", _encode_error_meta(
                        _curl_error_text(returncode, err), kind="transport",
                    ))
        except Exception as err:
            if not self.closed:
                self._put("exc", f"{err.__class__.__name__}: {str(err)[:250]}")
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        if pipe is not None:
                            pipe.close()
                    except Exception:
                        pass

    def _run(self) -> None:
        exe = curl_impersonate_path(self.cfg)
        if exe is not None:
            try:
                self._run_curl(exe)
            finally:
                self._put("end")
            return
        resp = None
        conn = None
        try:
            conn, target, extra_headers = _direct_connection(
                direct_chat_url(self.cfg), self.proxy, float(self.cfg.timeout_s),
            )
            headers = _direct_headers(self.cfg, stream=True, identity=self.identity)
            headers.update(extra_headers)
            conn.request("POST", target, body=self.body_bytes, headers=headers)
            resp = conn.getresponse()
            status = int(getattr(resp, "status", 200) or 200)
            if status < 200 or status >= 300:
                try:
                    raw = resp.read(MAX_ERROR_BODY)
                except Exception:
                    raw = b""
                self._put("http_error", _http_error_text(status, resp.headers, raw))
                return
            self.conn = conn
            self.resp = resp
            self._put("open", status)
            while not self.closed:
                raw = _read_sse_line(resp)
                if not raw:
                    break
                self._put("line", raw)
        except Exception as err:
            if not self.closed:
                self._put("exc", f"{err.__class__.__name__}: {str(err)[:250]}")
        finally:
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass
            _close_connection(conn)
            self._put("end")

    async def aclose(self) -> None:
        self.closed = True
        proc = self.proc
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass
        resp = self.resp
        if resp is not None:
            try:
                await asyncio.to_thread(resp.close)
            except Exception:
                pass
        conn = self.conn
        if conn is not None:
            try:
                await asyncio.to_thread(_close_connection, conn)
            except Exception:
                pass
        if self.task is not None and not self.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.task), timeout=3.0)
            except Exception:
                pass


# ------------------------------------------------------------------ engine
@dataclass
class IiiResult:
    text: str
    error: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    finish_reason: str = "stop"
    proxy: str | None = None
    duration_s: float = 0.0


AttemptEvent = tuple[str, Any]
AttemptFn = Callable[[IiiConfig, str, str, str | None, list[str] | None], AsyncIterator[AttemptEvent]]


async def run_cli_attempt(
    cfg: IiiConfig,
    prompt: str,
    model_id: str,
    proxy: str | None,
    files: list[str] | None = None,
) -> AsyncIterator[AttemptEvent]:
    """Run one CLI attempt, yielding ``text`` / ``error`` / ``usage`` events."""
    if files and len(prompt) > MAX_POSITIONAL_PROMPT_CHARS:
        yield (
            "error",
            f"prompt with attachments exceeds {MAX_POSITIONAL_PROMPT_CHARS} characters",
        )
        return
    cmd = build_command(cfg, model_id, files)
    # The CLI only honours --file when the message is a positional argument;
    # with stdin input the attachment is silently ignored.  Keep stdin for
    # long prompts without attachments.
    prompt_on_cli = bool(files)
    if prompt_on_cli:
        cmd.append(prompt)
    env = build_env(cfg, proxy)
    work = cfg.work
    try:
        Path(work).mkdir(parents=True, exist_ok=True)
    except OSError:
        work = str(home_dir())
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=work,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        yield ("error", "no III CLI found")
        return
    except Exception as exc:
        yield ("error", f"could not start the III CLI: {exc.__class__.__name__}")
        return

    async def _feed() -> None:
        try:
            if prompt_on_cli:
                if proc.stdin is not None:
                    proc.stdin.close()
                return
            assert proc.stdin is not None
            proc.stdin.write(prompt.encode("utf-8", "replace"))
            await proc.stdin.drain()
        except Exception:
            pass
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass

    feed_task = asyncio.create_task(_feed())
    stderr_task = asyncio.create_task(proc.stderr.read() if proc.stderr is not None else _empty_bytes())
    saw_error = ""
    saw_text = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + float(cfg.timeout_s)
    try:
        assert proc.stdout is not None
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except Exception:
                continue
            kind = event.get("type")
            if kind == "text":
                part = event.get("part") or {}
                text = part.get("text")
                if isinstance(text, str) and text:
                    saw_text = True
                    yield ("text", text)
            elif kind == "error":
                err = event.get("error") or event
                saw_error = _format_cli_error_event(err)
                yield ("error", saw_error)
            elif kind == "step_finish":
                part = event.get("part") or {}
                tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                reason = str(part.get("reason") or "stop")
                yield ("usage", {"input": int(tokens.get("input") or 0), "output": int(tokens.get("output") or 0), "reason": reason})
        remaining = max(1.0, deadline - loop.time())
        await asyncio.wait_for(proc.wait(), timeout=remaining)
    except asyncio.TimeoutError:
        _kill(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            pass
        yield ("error", f"timeout after {cfg.timeout_s}s")
    finally:
        feed_task.cancel()
        try:
            stderr_raw = await asyncio.wait_for(stderr_task, timeout=5)
        except Exception:
            stderr_task.cancel()
            stderr_raw = b""
        if not saw_text and not saw_error:
            tail = (stderr_raw or b"").decode("utf-8", "replace").strip()
            if tail:
                yield ("error", tail.splitlines()[-1][:300])
        if proc.returncode is None:
            _kill(proc)
            try:
                await proc.wait()
            except Exception:
                pass


async def _empty_bytes() -> bytes:
    return b""


class IiiEngine:
    """Routes requests over direct + psiphon exits and streams CLI output."""

    def __init__(
        self,
        catalog: IiiCatalog | None = None,
        config_loader: Callable[[], IiiConfig] | None = None,
        attempt_fn: AttemptFn | None = None,
    ) -> None:
        self.catalog = catalog or IiiCatalog()
        self.config_loader = config_loader or IiiConfig.load
        # An injected attempt_fn keeps the legacy prompt/CLI orchestration path
        # (used by tests and embedders); otherwise the transport decides.
        self._custom_attempt = attempt_fn is not None
        self.attempt_fn = attempt_fn or run_cli_attempt
        self._cooldowns: dict[str, float] = {}
        self._cooldown_reasons: dict[str, str] = {}
        self._cooldown_limit: dict[str, bool] = {}
        self._exit_cursor = 0
        self._lock = threading.Lock()
        self._sem: tuple[int, asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None
        self._waiting = 0
        self._state_loaded = False
        self._probe_cache: dict[str, tuple[float, bool]] = {}
        self._rotate_lock: asyncio.Lock | None = None
        self._last_rotate_at = 0.0
        self._route_rotated_at: dict[str, float] = {}
        self._preferred_exit: str | None = None
        self._last_exit: str | None = None
        self._identity_seq = 0
        self._rng = random.Random()
        self._double_layer_lock: asyncio.Lock | None = None
        self._last_double_layer_at = 0.0
        self.stats = {
            "requests": 0, "ok": 0, "failed": 0, "active": 0, "attempts": 0,
            "rotations": 0, "rotation_failures": 0, "limit_retries": 0,
            "ip_fallback_ok": 0, "ip_fallback_attempts": 0,
            "quota_breaker_hits": 0,
        }
        self._ip_fallback_last_try: dict[str, float] = {}
        self._ip_fallback_cooldowns: dict[str, tuple[float, str]] = {}
        # Pool-exhaustion circuit breaker (direct transport): when every
        # exit in a round fails with a limit error, remember when the pool
        # last proved exhausted so later requests skip the retry window,
        # WARP rotations and the sequential exit sweep, and go straight to
        # the per-IP providers until the earliest cooldown ends (then the
        # primary is probed again).  The state is also persisted next to the
        # route cooldowns (``iii-cooldowns.json``) so the gateway and both
        # relays share one breaker instead of re-proving exhaustion (and
        # re-waiting the retry window) independently after every restart.
        self._quota_exhausted_until: float = 0.0
        self._quota_exhausted_reason: str = ""
        # Watermark of the last shared (until, reason) this process adopted
        # or cleared.  Adoption re-checks the shared file whenever the local
        # breaker is closed, but never resurrects a value at or below the
        # watermark (i.e. one this process already cleared).
        self._quota_breaker_seen_until: float = 0.0
        self._quota_breaker_seen_reason: str = ""

    def _uses_direct(self, cfg: IiiConfig) -> bool:
        return cfg.transport != "cli" and not self._custom_attempt

    def _quota_breaker_open(self, cfg: IiiConfig) -> bool:
        """True while the pool just proved exhausted on every exit.

        Set when a full round of direct attempts failed on every exit with
        free-limit errors; cleared by any direct success, or when the
        earliest route cooldown expires (the breaker then re-proves itself
        with one real attempt before falling through again).  This is a
        latency optimisation only: it skips re-proving exhaustion on every
        request; when the window passes the primary is probed again, so a
        per-IP bucket that has recovered is picked up immediately.
        """
        if not bool(getattr(cfg, "include_ip_fallbacks", True)):
            return False
        if self._quota_exhausted_until <= time.time():
            # Adopt a breaker tripped by another gretong process (gateway /
            # relay / post-restart) before deciding we are closed.
            self._adopt_shared_quota_breaker(cfg)
        if self._quota_exhausted_until <= time.time():
            return False
        return bool(ip_fallback_providers(cfg))

    def _adopt_shared_quota_breaker(self, cfg: IiiConfig) -> None:
        """Adopt the persisted shared breaker when the local one is closed.

        Runs on every lookup while closed (cheap file read) so a breaker
        tripped by the gateway is picked up by long-lived relays too.  The
        seen-watermark prevents resurrecting a value this process already
        cleared; a strictly newer trip (later ``until``, or same window with
        a different reason) is always adopted.
        """
        if not getattr(cfg, "persist_state", False):
            return
        persisted = self._read_quota_breaker_file()
        if persisted is None:
            return
        until, reason = persisted
        if until <= time.time():
            return
        if until < self._quota_breaker_seen_until:
            return
        if (
            until == self._quota_breaker_seen_until
            and reason == self._quota_breaker_seen_reason
        ):
            return
        if until > self._quota_exhausted_until:
            self._quota_exhausted_until = until
            self._quota_exhausted_reason = reason
        self._quota_breaker_seen_until = until
        self._quota_breaker_seen_reason = reason

    def _read_quota_breaker_file(self) -> tuple[float, str] | None:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        item = data.get("quota_breaker")
        if not isinstance(item, dict):
            return None
        try:
            until = float(item.get("until") or 0)
        except (TypeError, ValueError):
            return None
        if until <= 0:
            return None
        return until, str(item.get("reason") or "")[:200]

    def _trip_quota_breaker(self, cfg: IiiConfig, errors: list[str]) -> None:
        """Open the breaker until the earliest cooling route could recover."""
        now = time.time()
        active = [
            until for until in self._cooldowns.values() if until > now
        ]
        if active:
            until = min(active)
        else:
            until = now + max(1.0, float(cfg.limit_cooldown_s or 300.0))
        self._quota_exhausted_until = until
        for error in errors:
            reason = _strip_error_meta(error)
            if _is_account_quota_error_text(error):
                self._quota_exhausted_reason = reason[:200]
                break
        self._quota_breaker_seen_until = float(self._quota_exhausted_until or 0.0)
        self._quota_breaker_seen_reason = self._quota_exhausted_reason or ""
        self._save_state(cfg)
        self.stats["quota_breaker_hits"] = int(self.stats.get("quota_breaker_hits", 0)) + 1

    def _clear_quota_breaker(self) -> None:
        # A direct success proves the pool is alive again: clear the local
        # copy and remove the shared entry so other processes stop skipping
        # the primary.  The seen-watermark records the cleared window so
        # this process cannot immediately re-adopt it on the next lookup.
        cleared_until = float(self._quota_exhausted_until or 0.0)
        shared = self._read_quota_breaker_file()
        if shared is not None and shared[0] > cleared_until:
            cleared_until, cleared_reason = shared
        else:
            cleared_reason = self._quota_exhausted_reason or ""
        self._quota_exhausted_until = 0.0
        self._quota_exhausted_reason = ""
        self._quota_breaker_seen_until = cleared_until
        self._quota_breaker_seen_reason = cleared_reason
        try:
            self._save_state(self.config_loader())
        except Exception:
            pass

    def _quota_wait_is_futile(self, deadline: float) -> bool:
        """True when no route cooldown can expire inside the retry window.

        Free-limit errors with a short ``Retry-After`` (seconds) are still
        worth waiting out inside the window; exhaustion only becomes futile
        to wait through when every cooldown outlasts the remaining window
        (the production case: ~1 h cooldowns vs a 45 s window).
        """
        now = time.time()
        remaining_window = max(0.0, float(deadline) - time.monotonic())
        active = [until - now for until in self._cooldowns.values() if until > now]
        if not active:
            return True
        return min(active) > remaining_window

    def _next_identity(self) -> int:
        with self._lock:
            value = self._identity_seq
            self._identity_seq += 1
        return value

    async def _direct_attempt_json(
        self, cfg: IiiConfig, model_id: str, payload: dict[str, Any], proxy: str | None,
    ) -> tuple[dict[str, Any] | None, str]:
        body = _direct_body(payload, model_id, stream=False)
        data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        identity = self._next_identity()
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_direct_post_json_sync, cfg, data, proxy, identity),
                timeout=float(cfg.timeout_s) + 5.0,
            )
        except asyncio.TimeoutError:
            return None, f"timeout after {cfg.timeout_s}s"

    def _hedge_width(self, cfg: IiiConfig, queue: list[str | None]) -> int:
        """Concurrent attempts for the first direct round (1 = sequential).

        Hedging only applies when the plan holds at least two *proxy* exits:
        racing needs somewhere to race to, and single-exit plans keep their
        exact sequential rotation/retry semantics (including the direct
        route, whose failure drives WARP rotation in the tests and in
        production).
        """
        configured = int(getattr(cfg, "hedge_parallel_attempts", 0) or 0)
        proxies = sum(1 for item in queue if item is not None)
        if configured <= 1 or proxies < 2:
            return 1
        slots = max(1, int(cfg.max_parallel or 1))
        return max(1, min(configured, slots, len(queue)))

    async def _hedged_direct_attempts_json(
        self, cfg: IiiConfig, model_id: str, payload: dict[str, Any],
        proxies: list[str | None],
    ) -> tuple[tuple[str | None, dict[str, Any]] | None, list[tuple[str | None, str]], str]:
        """Race the first ``len(proxies)`` exits; first success wins.

        Each attempt holds one work slot.  Losers are cancelled without
        recording cooldowns (a cancelled attempt proves nothing about its
        exit) and without counting as failed attempts.  Returns
        ``(winner, failures)`` where failures are the completed non-client
        errors in completion order.
        """
        async def attempt(proxy: str | None, sem: asyncio.Semaphore) -> tuple[str | None, dict[str, Any] | None, str]:
            self.stats["attempts"] += 1
            self.stats["active"] += 1
            try:
                data, error = await self._direct_attempt_json(cfg, model_id, payload, proxy)
                return proxy, data, error
            finally:
                self.stats["active"] -= 1
                sem.release()

        sem = await self._acquire_slot(cfg)
        # First attempt runs on the already-acquired slot; the rest acquire
        # their own (bounded waiting, same as sequential attempts).
        tasks: list[asyncio.Task[tuple[str | None, dict[str, Any] | None, str]]] = []
        others_acquired: list[asyncio.Semaphore] = []

        async def attempt_with_slot(proxy: str | None) -> tuple[str | None, dict[str, Any] | None, str]:
            own = await self._acquire_slot(cfg)
            others_acquired.append(own)
            return await attempt(proxy, own)

        first = proxies[0]
        tasks.append(asyncio.create_task(attempt(first, sem)))
        for proxy in proxies[1:]:
            tasks.append(asyncio.create_task(attempt_with_slot(proxy)))
        winner: tuple[str | None, dict[str, Any]] | None = None
        failures: list[tuple[str | None, str]] = []
        client_error = ""
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    proxy, data, error = task.result()
                    if data is not None:
                        winner = (proxy, data)
                        break
                    if _is_client_error_text(error):
                        client_error = error
                        failures.append((proxy, error))
                        continue
                    failures.append((proxy, error))
                if winner is not None or client_error:
                    break
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        return winner, failures, client_error

    # ------------------------------------------------- per-IP quota providers
    def _ip_fallback_key(self, label: str, proxy: str | None) -> str:
        return f"ip:{label}@{_route_key(proxy)}"

    def _ip_fallback_routes(self, cfg: IiiConfig) -> list[str | None]:
        """Exits for per-IP providers: pinned list, else the pooled exits.

        An exit that is cooling down for opencode.ai is still a fresh *IP*
        for a per-IP provider, so routes must NOT be filtered by opencode
        cooldowns here -- only the provider's own per-exit cooldowns apply.
        Ordering follows the pool policy.
        """
        pinned = [normalize_exit(item) for item in (cfg.ip_fallback_exits or [])]
        pinned = [item for item in pinned if item]
        if pinned:
            return list(dict.fromkeys(pinned))
        exits = effective_exits(cfg)
        with self._lock:
            ordered = self._order_exits_locked(cfg, exits) if exits else []
        routes: list[str | None] = []
        if cfg.direct_first:
            routes.append(None)
        routes.extend(ordered)
        if not cfg.direct_first:
            routes.append(None)
        return list(dict.fromkeys(routes))

    async def _ip_fallback_attempt(
        self, cfg: IiiConfig, provider: dict[str, str], payload: dict[str, Any],
        proxy: str | None, *,
        timeout_s: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """One buffered attempt against a keyless per-IP provider endpoint."""
        url = ip_fallback_endpoint(provider.get("base_url") or "")
        if not url:
            return None, "invalid per-IP fallback base URL"
        body = _direct_body(payload, provider.get("model") or "", stream=False)
        data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        identity = self._next_identity()
        timeout = float(
            timeout_s if timeout_s is not None
            else (cfg.ip_fallback_timeout_s or cfg.fallback_timeout_s or 60.0)
        )
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    _post_json_sync_at, cfg, url, data, proxy, identity,
                    timeout_s=timeout,
                    token=(provider.get("token") or ""),
                    opencode_identity=False,
                ),
                timeout=timeout + 5.0,
            )
        except asyncio.TimeoutError:
            return None, f"timeout after {timeout:.0f}s"

    def _ip_fallback_cooling(self, key: str) -> bool:
        item = self._ip_fallback_cooldowns.get(key)
        return bool(item and item[0] > time.time())

    def _ip_fallback_ready(self, cfg: IiiConfig, label: str) -> bool:
        interval = max(0.0, float(cfg.ip_fallback_min_interval_s or 0.0))
        if interval <= 0:
            return True
        return time.time() - self._ip_fallback_last_try.get(label, 0.0) >= interval

    async def _try_ip_fallbacks(
        self, cfg: IiiConfig, payload: dict[str, Any], *,
        public_model: str = "", timeout_s: float | None = None,
    ) -> dict[str, Any] | None:
        """Try the configured per-IP providers through local exits.

        Each provider is throttled by ``ip_fallback_min_interval_s`` and each
        provider+exit pair has its own cooldown, so a daily per-IP allowance
        is spent across the exit pool instead of being hammered on one IP.
        Returns a normalised completion dict (the caller stamps its model).
        """
        if not bool(getattr(cfg, "include_ip_fallbacks", True)):
            return None
        providers = ip_fallback_providers(cfg)
        if not providers:
            return None
        routes = self._ip_fallback_routes(cfg)
        for provider in providers:
            label = provider.get("label") or provider.get("model") or "ip"
            if not self._ip_fallback_ready(cfg, label):
                continue
            for proxy in routes:
                key = self._ip_fallback_key(label, proxy)
                if self._ip_fallback_cooling(key):
                    continue
                self._ip_fallback_last_try[label] = time.time()
                self.stats["ip_fallback_attempts"] = int(self.stats.get("ip_fallback_attempts", 0)) + 1
                data, error = await self._ip_fallback_attempt(
                    cfg, provider, payload, proxy, timeout_s=timeout_s,
                )
                if data is not None:
                    self._ip_fallback_cooldowns.pop(key, None)
                    self.stats["ip_fallback_ok"] = int(self.stats.get("ip_fallback_ok", 0)) + 1
                    result = dict(data)
                    result["model"] = public_model or provider.get("model") or ""
                    if "id" not in result:
                        result["id"] = "chatcmpl-" + uuid.uuid4().hex[:24]
                    if "object" not in result:
                        result["object"] = "chat.completion"
                    return result
                if _is_client_error_text(error):
                    # Request-shape error (e.g. prompt too large for this
                    # provider): trying other exits cannot fix it.
                    break
                retry_after = _limit_wait(error, cfg.limit_cooldown_s)
                if retry_after is not None:
                    seconds = retry_after
                elif _is_rotation_transport_error(error):
                    # The exit could not reach the provider at all (dead
                    # tunnel): short cooldown so the pool keeps rotating
                    # instead of parking this IP for the full quota window.
                    seconds = float(cfg.exit_cooldown_s or 120.0)
                else:
                    seconds = max(
                        float(cfg.exit_cooldown_s or 120.0),
                        float(cfg.direct_cooldown_s or 60.0),
                    )
                self._ip_fallback_cooldowns[key] = (
                    time.time() + max(1.0, float(seconds)),
                    _strip_error_meta(error)[:200],
                )
        return None

    async def _ip_fallback_buffered(
        self, cfg: IiiConfig, public_model: str, payload: dict[str, Any], stream: bool,
    ) -> IiiCompletion | None:
        """Serve a request from the per-IP providers (buffered, no live stream)."""
        sem = await self._acquire_slot(cfg)
        try:
            self.stats["active"] += 1
            try:
                data = await self._try_ip_fallbacks(
                    cfg, payload, public_model=public_model,
                )
            finally:
                self.stats["active"] -= 1
        finally:
            sem.release()
        if data is None:
            return None
        if stream:
            return IiiCompletion(
                stream=True,
                chunks=completion_to_sse(data),
                model=public_model,
            )
        return IiiCompletion(stream=False, data=data, model=public_model)

    def ip_fallback_status(self, cfg: IiiConfig) -> dict[str, Any]:
        """Configured per-IP providers, cooldowns and lifetime counters."""
        # Reflect a breaker tripped by another process even when this one has
        # not served a direct request since (health-only processes included).
        if self._quota_exhausted_until <= time.time():
            self._adopt_shared_quota_breaker(cfg)
        now = time.time()
        providers: list[dict[str, Any]] = []
        for provider in ip_fallback_providers(cfg):
            label = provider.get("label") or ""
            cooling = {
                key[len("ip:"):]: round(until - now, 1)
                for key, (until, _reason) in self._ip_fallback_cooldowns.items()
                if key.startswith(f"ip:{label}@") and until > now
            }
            providers.append({
                "label": label,
                "base_url": provider.get("base_url") or "",
                "model": provider.get("model") or "",
                "has_token": bool(provider.get("token")),
                "cooling_routes": cooling,
                "next_try_in_s": round(
                    max(0.0, float(cfg.ip_fallback_min_interval_s or 0.0)
                        - (now - self._ip_fallback_last_try.get(label, 0.0))),
                    1,
                ) if self._ip_fallback_last_try.get(label) else 0.0,
            })
        remaining = max(0.0, float(self._quota_exhausted_until) - now)
        return {
            "enabled": bool(getattr(cfg, "include_ip_fallbacks", True)),
            "providers": providers,
            "exits": list(cfg.ip_fallback_exits or []),
            "min_interval_s": float(cfg.ip_fallback_min_interval_s or 0.0),
            "timeout_s": float(cfg.ip_fallback_timeout_s or 0.0),
            "attempts": int(self.stats.get("ip_fallback_attempts", 0)),
            "ok": int(self.stats.get("ip_fallback_ok", 0)),
            "quota_breaker": {
                "open": bool(
                    bool(getattr(cfg, "include_ip_fallbacks", True))
                    and remaining > 0
                    and ip_fallback_providers(cfg)
                ),
                "remaining_s": round(remaining, 1),
                "reason": self._quota_exhausted_reason or "",
                "hits": int(self.stats.get("quota_breaker_hits", 0)),
            },
        }

    def _semaphore(self, cfg: IiiConfig) -> asyncio.Semaphore:
        limit = max(1, int(cfg.max_parallel or 1))
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem[0] != limit or self._sem[1] is not loop:
            self._sem = (limit, loop, asyncio.Semaphore(limit))
            self._waiting = 0
        return self._sem[2]

    async def _acquire_slot(self, cfg: IiiConfig) -> asyncio.Semaphore:
        """Acquire a work slot with bounded waiting (queue backpressure)."""
        sem = self._semaphore(cfg)
        if not sem.locked():
            await sem.acquire()
            return sem
        max_queue = max(0, int(cfg.max_queue if cfg.max_queue is not None else 64))
        if self._waiting >= max_queue:
            raise IiiBusyError(
                f"III queue is full (max_queue={max_queue}, waiting={self._waiting})",
                retry_after_s=max(1.0, min(5.0, float(cfg.queue_timeout_s or 20.0) / 4.0)),
            )
        self._waiting += 1
        try:
            timeout = max(0.1, float(cfg.queue_timeout_s or 20.0))
            await asyncio.wait_for(sem.acquire(), timeout=timeout)
        except asyncio.TimeoutError:
            raise IiiBusyError(
                f"III queue wait timed out after {cfg.queue_timeout_s}s",
                retry_after_s=max(1.0, min(5.0, float(cfg.queue_timeout_s or 20.0) / 4.0)),
            ) from None
        finally:
            self._waiting -= 1
        return sem

    # ----------------------------------------------------------- state
    def _state_path(self) -> Path:
        return store_dir() / "iii-cooldowns.json"

    def _read_state_file(self) -> dict[str, tuple[float, str, bool]]:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8"))
        except Exception:
            return {}
        items = data.get("cooldowns") if isinstance(data, dict) and isinstance(data.get("cooldowns"), dict) else data
        if not isinstance(items, dict):
            return {}
        out: dict[str, tuple[float, str, bool]] = {}
        for key, item in items.items():
            if not isinstance(item, dict):
                continue
            try:
                until = float(item.get("until") or 0)
            except (TypeError, ValueError):
                continue
            if until > 0:
                out[str(key)] = (
                    until,
                    str(item.get("reason") or "")[:200],
                    bool(item.get("limit")),
                )
        return out

    def _merge_state(self, cfg: IiiConfig) -> None:
        """Refresh in-memory cooldowns with entries written by other processes."""
        self._ensure_state(cfg)
        if not cfg.persist_state:
            return
        now = time.time()
        for key, (until, reason, limit) in self._read_state_file().items():
            if until > now and until > self._cooldowns.get(key, 0.0):
                self._cooldowns[key] = until
                self._cooldown_reasons[key] = reason
                self._cooldown_limit[key] = limit

    def _ensure_state(self, cfg: IiiConfig) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        if not cfg.persist_state:
            return
        now = time.time()
        for key, (until, reason, limit) in self._read_state_file().items():
            if until > now and until > self._cooldowns.get(key, 0.0):
                self._cooldowns[key] = until
                self._cooldown_reasons[key] = reason
                self._cooldown_limit[key] = limit

    def _save_state(self, cfg: IiiConfig, *, drop: set[str] | None = None) -> None:
        if not cfg.persist_state:
            return
        now = time.time()
        drop = drop or set()
        path = self._state_path()
        tmp = ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with exclusive(path):
                # Merge on-disk entries (possibly written by the gateway while
                # this relay ran, or vice versa) so a save never clobbers a
                # cooldown another process recorded for a different route.
                merged: dict[str, tuple[float, str, bool]] = {}
                local = {
                    key: (until, self._cooldown_reasons.get(key, ""), bool(self._cooldown_limit.get(key)))
                    for key, until in self._cooldowns.items()
                }
                for source in (self._read_state_file(), local):
                    for key, (until, reason, limit) in source.items():
                        if key in drop or until <= now:
                            continue
                        current = merged.get(key)
                        if current is None or until > current[0]:
                            merged[key] = (until, reason, limit)
                for key in list(self._cooldowns):
                    if key in drop or self._cooldowns[key] <= now:
                        self._cooldowns.pop(key, None)
                        self._cooldown_reasons.pop(key, None)
                        self._cooldown_limit.pop(key, None)
                for key, (until, reason, limit) in merged.items():
                    if until > self._cooldowns.get(key, 0.0):
                        self._cooldowns[key] = until
                        self._cooldown_reasons[key] = reason
                        self._cooldown_limit[key] = limit
                active = {
                    key: {
                        "until": round(until, 3),
                        "reason": reason,
                        "limit": limit,
                    }
                    for key, (until, reason, limit) in merged.items()
                }
                # Persist the pool-exhaustion breaker alongside the route
                # cooldowns so every gretong process sharing this home trips
                # (and clears) the same breaker.  Rules:
                # * local open (until > now): wins, written as-is;
                # * local closed by an explicit clear (seen-watermark set
                #   with until <= now): the shared entry is removed (a direct
                #   success proved the pool alive) -- unless another process
                #   re-tripped it to a strictly later window meanwhile;
                # * local never seen: keep the shared entry, adopt it once.
                payload: dict[str, Any] = {"cooldowns": active}
                shared_until, shared_reason = 0.0, ""
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(existing, dict):
                        item = existing.get("quota_breaker")
                        if isinstance(item, dict):
                            shared_until = float(item.get("until") or 0)
                            shared_reason = str(item.get("reason") or "")[:200]
                except Exception:
                    shared_until, shared_reason = 0.0, ""
                local_until = float(self._quota_exhausted_until or 0.0)
                if local_until > now and local_until >= shared_until:
                    payload["quota_breaker"] = {
                        "until": round(local_until, 3),
                        "reason": self._quota_exhausted_reason or "",
                    }
                elif self._quota_breaker_seen_until > 0 and local_until <= now:
                    # This process cleared (or expired) the breaker: drop the
                    # shared entry so peers stop skipping the primary.  A peer
                    # that re-tripped later will simply write it again.
                    pass
                elif shared_until > now:
                    payload["quota_breaker"] = {
                        "until": round(shared_until, 3),
                        "reason": shared_reason,
                    }
                    if shared_until > local_until and not self._quota_breaker_seen_until:
                        self._quota_exhausted_until = shared_until
                        self._quota_exhausted_reason = shared_reason
                        self._quota_breaker_seen_until = shared_until
                        self._quota_breaker_seen_reason = shared_reason
                fd, tmp = tempfile.mkstemp(prefix=".iii-cd-", suffix=".json", dir=str(path.parent))
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
                os.replace(tmp, path)
        except Exception:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    # ------------------------------------------------------------ routing
    def _order_exits_locked(self, cfg: IiiConfig, exits: list[str]) -> list[str]:
        """Order healthy candidates according to the configured pool policy."""
        if not exits:
            return []
        policy = str(getattr(cfg, "exit_policy", "rotate") or "rotate").strip().lower()
        if policy == "sticky":
            preferred = self._preferred_exit
            if preferred in exits:
                return [preferred] + [item for item in exits if item != preferred]
            start = self._exit_cursor % len(exits)
            self._exit_cursor = (start + 1) % len(exits)
            return exits[start:] + exits[:start]
        if policy == "random":
            weights = {
                normalize_exit(key): float(value)
                for key, value in (getattr(cfg, "exit_weights", None) or {}).items()
            }
            pool = list(exits)
            ordered: list[str] = []
            while pool:
                ws = [max(0.0001, weights.get(item, 1.0)) for item in pool]
                pick = self._rng.choices(range(len(pool)), weights=ws, k=1)[0]
                if not ordered and len(pool) > 1 and pool[pick] == self._last_exit:
                    others = [idx for idx in range(len(pool)) if idx != pick]
                    if others:
                        pick = self._rng.choices(others, weights=[ws[idx] for idx in others], k=1)[0]
                ordered.append(pool.pop(pick))
            return ordered
        # ``rotate`` (legacy default): round-robin, advancing once per plan.
        start = self._exit_cursor % len(exits)
        self._exit_cursor = (start + 1) % len(exits)
        return exits[start:] + exits[:start]

    def route_plan(self, cfg: IiiConfig, skip: set[str] | None = None) -> list[str | None]:
        self._merge_state(cfg)
        now = time.time()
        skip = skip or set()
        proxies: list[str] = []
        with self._lock:
            exits = effective_exits(cfg)
            if exits:
                ordered = self._order_exits_locked(cfg, exits)
                proxies = ordered
        order: list[str | None] = []
        if cfg.direct_first:
            order.append(None)
        order.extend(proxies)
        if not cfg.direct_first:
            order.append(None)
        plan: list[str | None] = []
        for proxy in order:
            key = _route_key(proxy)
            if key in skip:
                continue
            if self._cooldowns.get(key, 0.0) > now:
                continue
            if proxy is not None:
                host, port = _host_port(proxy)
                cached = self._probe_cache.get(key)
                if cached and cached[0] > now and not cached[1]:
                    continue
            plan.append(proxy)
        return plan

    async def _tcp_alive(self, proxy: str, timeout: float = 2.0) -> bool:
        host, port = _host_port(proxy)
        if not host:
            return False
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            del reader
            return True
        except Exception:
            return False

    async def _probe_route(self, cfg: IiiConfig, proxy: str) -> bool:
        """Liveness probe for one exit, with protocol checks for local Tor/usque."""
        if _is_local_auto_proxy(cfg, proxy):
            return await asyncio.to_thread(_local_exit_ready, proxy)
        return await self._tcp_alive(proxy)

    async def _usable_plan(self, cfg: IiiConfig) -> list[str | None]:
        """Route plan with a quick liveness check on proxy exits."""
        plan = self.route_plan(cfg)
        alive: list[str | None] = []
        now = time.time()
        for proxy in plan:
            if proxy is None:
                alive.append(None)
                continue
            key = _route_key(proxy)
            cached = self._probe_cache.get(key)
            if cached and cached[0] > now:
                ok = cached[1]
            else:
                ok = await self._probe_route(cfg, proxy)
                self._probe_cache[key] = (now + 10.0, ok)
            if ok:
                alive.append(proxy)
            else:
                self._cooldown_reasons[key] = "exit is not reachable"
        return alive

    def _mark_failure(self, cfg: IiiConfig, proxy: str | None, reason: str, retry_after: float | None = None) -> None:
        self._ensure_state(cfg)
        key = _route_key(proxy)
        if proxy is not None:
            self._last_exit = proxy
        seconds = retry_after if retry_after is not None else (cfg.exit_cooldown_s if proxy else cfg.direct_cooldown_s)
        self._cooldowns[key] = time.time() + max(1.0, float(seconds))
        self._cooldown_reasons[key] = _strip_error_meta(reason)[:200]
        self._cooldown_limit[key] = retry_after is not None or _is_limit_error_text(reason)
        self._save_state(cfg)

    def _mark_success(self, proxy: str | None, cfg: IiiConfig | None = None) -> None:
        key = _route_key(proxy)
        if proxy is not None:
            self._last_exit = proxy
            self._preferred_exit = proxy
        had = key in self._cooldowns or key in self._cooldown_reasons or key in self._cooldown_limit
        self._cooldowns.pop(key, None)
        self._cooldown_reasons.pop(key, None)
        self._cooldown_limit.pop(key, None)
        if had and cfg is not None:
            # ``drop`` removes the cooldown from the shared file as well, even
            # if another process wrote it while this request was in flight.
            self._save_state(cfg, drop={key})

    def _rotation_target(self, cfg: IiiConfig, proxy: str | None) -> tuple[Path, int] | None:
        """Return ``(script, port)`` when ``proxy`` can be rotated on a 429."""
        if not cfg.rotate_on_limit or not proxy:
            return None
        script = direct_rotate_script(cfg)
        if script is None:
            return None
        host, port = _host_port(proxy)
        if not host or port <= 0:
            return None
        if _is_warp_rotate_script(script):
            warp_ports = {_host_port(url)[1] for url in warp_exit_urls()}
            if port not in warp_ports:
                return None
        return script, port

    def _rotation_possible(self, cfg: IiiConfig, proxy: str | None) -> bool:
        """True if a limit/dead-route rotation is configured for ``proxy``."""
        if not cfg.rotate_on_limit or not proxy:
            return False
        if self._rotation_target(cfg, proxy) is not None:
            return True
        return bool(_tor_control_endpoint(cfg, proxy))

    async def _maybe_rotate(self, cfg: IiiConfig, proxy: str | None) -> str | None:
        """Rotate a rate-limited or dead route, returning the route to retry.

        For a WARP route this runs the rotation script and follows a moved
        SOCKS5 listener; for Tor it sends SIGNAL NEWNYM over the control port.
        ``None`` means rotation failed or was throttled.
        """
        if proxy is None or not cfg.rotate_on_limit:
            return None
        tor_control = _tor_control_endpoint(cfg, proxy)
        target = None if tor_control else self._rotation_target(cfg, proxy)
        if not tor_control and target is None:
            return None
        if self._rotate_lock is None:
            self._rotate_lock = asyncio.Lock()
        async with self._rotate_lock:
            now = time.time()
            min_interval = max(0.0, float(cfg.rotate_min_interval_s if cfg.rotate_min_interval_s is not None else 20.0))
            key = _route_key(proxy)
            if min_interval > 0 and now - self._last_rotate_at < min_interval:
                return None
            if min_interval > 0 and now - self._route_rotated_at.get(key, 0.0) < min_interval:
                return None
            self._last_rotate_at = now
            self._route_rotated_at[key] = now
            if tor_control:
                ok = await asyncio.to_thread(_tor_newnym, tor_control)
                if not ok:
                    self.stats["rotation_failures"] += 1
                    return None
                self.stats["rotations"] += 1
                self._mark_success(proxy, cfg)
                self._probe_cache[key] = (time.time() + 10.0, True)
                return proxy
            assert target is not None
            script, port = target
            timeout = max(5.0, float(cfg.rotate_timeout_s or 90.0))
            warp_script = _is_warp_rotate_script(script)
            warp_before = set(warp_exit_urls()) if warp_script else set()
            proc: asyncio.subprocess.Process | None = None
            ok = False
            try:
                proc = await asyncio.create_subprocess_exec(
                    *_rotate_argv(script, port),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=timeout)
                ok = proc.returncode == 0
            except BaseException as exc:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except Exception:
                        pass
                if isinstance(exc, asyncio.CancelledError):
                    raise
                ok = False
            if not ok:
                self.stats["rotation_failures"] += 1
                return None
            route = proxy
            if warp_script:
                # A WARP script may have moved the slot to a new local port
                # (e.g. the old wireproxy could not be stopped): follow it.
                warp_after = set(warp_exit_urls())
                if proxy not in warp_after:
                    added = sorted(warp_after - warp_before)
                    if added:
                        route = added[0]
            self.stats["rotations"] += 1
            self._mark_success(proxy, cfg)
            if route != proxy:
                self._mark_success(route, cfg)
            self._probe_cache[_route_key(route)] = (time.time() + 10.0, True)
            return route

    async def _try_double_layer(self, cfg: IiiConfig) -> bool:
        """Run the optional external double-layer helper when the pool is dry.

        Bundled ``wireproxy``/``usque`` cannot dial through an upstream proxy,
        so true WARP-over-Psiphon chaining is delegated to an operator script
        that (re)creates chained exits in ``exit_file``.  This hook never
        claims double-layer works unless that script succeeds.
        """
        raw = str(getattr(cfg, "double_layer_script", "") or "").strip()
        if not raw:
            return False
        path = Path(raw).expanduser()
        if not path.is_absolute() and not path.exists():
            candidate = home_dir() / path
            if candidate.exists():
                path = candidate
        if not path.exists():
            return False
        if self._double_layer_lock is None:
            self._double_layer_lock = asyncio.Lock()
        async with self._double_layer_lock:
            now = time.time()
            min_interval = max(0.0, float(cfg.rotate_min_interval_s or 0.0))
            if min_interval > 0 and now - self._last_double_layer_at < min_interval:
                return False
            self._last_double_layer_at = now
            suffix = path.suffix.lower()
            if suffix == ".ps1":
                argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)]
            elif suffix == ".py":
                argv = [sys.executable, str(path)]
            else:
                argv = [str(path)]
            proc: asyncio.subprocess.Process | None = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(
                    proc.wait(), timeout=max(5.0, float(cfg.rotate_timeout_s or 90.0)),
                )
                return proc.returncode == 0
            except Exception:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except Exception:
                        pass
                return False

    async def _plan_for_request(self, cfg: IiiConfig) -> list[str | None]:
        """Usable route plan; rotate a cooling route or call the chain helper."""
        plan = await self._usable_plan(cfg)
        if not self._uses_direct(cfg):
            return plan
        has_proxy = any(proxy is not None for proxy in plan)
        now = time.time()
        if cfg.rotate_on_limit and not plan:
            candidates: list[tuple[int, float, str]] = []
            for proxy in effective_exits(cfg):
                if proxy is None or not self._rotation_possible(cfg, proxy):
                    continue
                key = _route_key(proxy)
                cooling = self._cooldowns.get(key, 0.0) > now
                last_tried = self._route_rotated_at.get(key, 0.0)
                # Cooling routes first, and among them the least recently tried
                # slot, so one failing rotation does not starve the other slots.
                candidates.append((0 if cooling else 1, last_tried, proxy))
            candidates.sort(key=lambda item: (item[0], item[1]))
            for _priority, _last_tried, proxy in candidates:
                rotated = await self._maybe_rotate(cfg, proxy)
                if rotated:
                    return [rotated]
        # An optional double-layer helper is only consulted when no proxy exit
        # is usable.  If direct is preferred first, leave the direct-only plan
        # alone until direct has actually failed/cooled.
        if (
            not has_proxy
            and str(getattr(cfg, "double_layer_script", "") or "").strip()
            and (not plan or not cfg.direct_first)
        ):
            before = set(effective_exits(cfg))
            if await self._try_double_layer(cfg):
                after = set(effective_exits(cfg))
                for route in after - before:
                    self._cooldowns.pop(route, None)
                    self._cooldown_reasons.pop(route, None)
                    self._cooldown_limit.pop(route, None)
                replanned = await self._usable_plan(cfg)
                if replanned:
                    return replanned
        return plan

    def _earliest_cooldown_remaining(self) -> float | None:
        now = time.time()
        remaining = [until - now for until in self._cooldowns.values() if until > now]
        return min(remaining) if remaining else None

    def _has_limit_retry_opportunity(self, cfg: IiiConfig, deadline: float) -> bool:
        """Could a fresh exit or an expiring cooldown yield a route in time?"""
        now = time.time()
        window_end = now + max(0.0, deadline - time.monotonic())
        for until in self._cooldowns.values():
            if now < until <= window_end:
                return True
        if cfg.rotate_on_limit and self._uses_direct(cfg):
            min_interval = max(0.0, float(cfg.rotate_min_interval_s or 0.0))
            global_ready = self._last_rotate_at + min_interval if min_interval > 0 else 0.0
            for proxy in effective_exits(cfg):
                if proxy is None or not self._rotation_possible(cfg, proxy):
                    continue
                key = _route_key(proxy)
                ready = max(global_ready, self._route_rotated_at.get(key, 0.0) + min_interval)
                if ready <= window_end:
                    return True
        if str(getattr(cfg, "double_layer_script", "") or "").strip():
            min_interval = max(0.0, float(cfg.rotate_min_interval_s or 0.0))
            if self._last_double_layer_at + min_interval <= window_end:
                return True
        return False

    async def _next_limit_retry_plan(self, cfg: IiiConfig, deadline: float) -> list[str | None]:
        """Wait inside the bounded retry window until a fresh route is ready."""
        interval = max(0.05, float(cfg.limit_retry_interval_s or 15.0))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.01:
                return []
            if not self._has_limit_retry_opportunity(cfg, deadline):
                return []
            delay = min(interval, remaining)
            earliest = self._earliest_cooldown_remaining()
            if earliest is not None and earliest > 0:
                delay = min(delay, max(0.02, earliest))
            await asyncio.sleep(max(0.01, delay))
            self.stats["limit_retries"] += 1
            plan = await self._plan_for_request(cfg)
            if plan:
                return plan

    def _cooling_error(self, cfg: IiiConfig) -> IiiError:
        now = time.time()
        active = {k: until - now for k, until in self._cooldowns.items() if until > now}
        retry_after = min(active.values()) if active else None
        limit = any(
            self._cooldown_limit.get(key, False) or _is_limit_error_text(self._cooldown_reasons.get(key, ""))
            for key, remaining in active.items()
            if remaining > 0
        )
        if limit and retry_after is None:
            retry_after = float(cfg.limit_cooldown_s)
        return IiiError("every exit route is cooling down", retry_after_s=retry_after, limit=limit)

    def _aggregate_error(self, cfg: IiiConfig, errors: list[str]) -> IiiError:
        now = time.time()
        active = [(key, until - now) for key, until in self._cooldowns.items() if until > now]
        retry_after = min((remaining for _, remaining in active), default=None)
        limit = any(
            self._cooldown_limit.get(key, False) or _is_limit_error_text(self._cooldown_reasons.get(key, ""))
            for key, _ in active
        ) or any(
            _is_limit_error_text(error) for error in errors
        )
        message = "; ".join(errors[-3:]) or "all III attempts failed"
        return IiiError(message, retry_after_s=retry_after, limit=limit)

    def cooldowns(self) -> dict[str, dict[str, Any]]:
        now = time.time()
        out: dict[str, dict[str, Any]] = {}
        for key, until in self._cooldowns.items():
            if until > now:
                out[key] = {"seconds_remaining": round(until - now, 1), "reason": self._cooldown_reasons.get(key, "")}
        return out

    async def _consume(
        self, cfg: IiiConfig, prompt: str, model_id: str, proxy: str | None,
        files: list[str] | None = None,
    ) -> IiiResult:
        started = time.time()
        text = ""
        error = ""
        tokens_in = tokens_out = 0
        reason = "stop"
        try:
            async for kind, value in self.attempt_fn(cfg, prompt, model_id, proxy, files):
                if kind == "text":
                    text += str(value)
                elif kind == "error":
                    error = str(value)
                elif kind == "usage" and isinstance(value, dict):
                    tokens_in = int(value.get("input") or tokens_in)
                    tokens_out = int(value.get("output") or tokens_out)
                    if value.get("reason"):
                        reason = str(value.get("reason") or "stop")
        except Exception as exc:
            error = error or f"{exc.__class__.__name__}: {exc}"
        if text:
            return IiiResult(text=text, tokens_in=tokens_in, tokens_out=tokens_out, finish_reason=_finish_reason(reason), proxy=proxy, duration_s=time.time() - started)
        return IiiResult(text="", error=error or "empty answer", proxy=proxy, duration_s=time.time() - started)

    async def complete(self, public_model: str, payload: dict[str, Any], stream: bool = False) -> IiiCompletion:
        """Produce a completion for an III model (``@grt/iii/<id>``)."""
        cfg = self.config_loader()
        if not cfg.effective_enabled:
            raise IiiError("the III engine is disabled")
        model_id = self.catalog.resolve_id(public_model)
        if not model_id:
            raise IiiError(f"model {public_model} is not in the III catalog")
        if self._uses_direct(cfg):
            # Stateless bridge: forward the caller's OpenAI request as-is.
            self.stats["requests"] += 1
            request_payload = payload if isinstance(payload, dict) else {}
            if not isinstance(request_payload.get("messages"), list):
                self.stats["failed"] += 1
                raise IiiError(_encode_error_meta("messages must be a list", status=400, kind="invalid-request"))
            # Pool-exhaustion breaker: a previous round already proved every
            # exit exhausted, so skip the plan/rotation/retry sweep and answer
            # from the per-IP providers until the earliest cooldown expires
            # (then the primary is probed again automatically).
            if self._quota_breaker_open(cfg):
                served = await self._ip_fallback_buffered(
                    cfg, public_model, request_payload, stream,
                )
                if served is not None:
                    self.stats["ok"] += 1
                    return served
                self.stats["failed"] += 1
                raise self._cooling_error(cfg)
            plan = await self._plan_for_request(cfg)
            if not plan:
                # Every opencode.ai exit is cooling down (the free quota is
                # exhausted on all of them right now): fall through to the
                # per-IP quota providers before failing the request.
                served = await self._ip_fallback_buffered(
                    cfg, public_model, request_payload, stream,
                )
                if served is not None:
                    self.stats["ok"] += 1
                    return served
                self.stats["failed"] += 1
                raise self._cooling_error(cfg)
            if stream:
                return await self._complete_direct_stream(cfg, public_model, model_id, request_payload, plan)
            return await self._complete_direct_json(cfg, public_model, model_id, request_payload, plan)
        messages = payload.get("messages") if isinstance(payload, dict) else None

        specs = normalize_tools(payload.get("tools") if isinstance(payload, dict) else None)
        choice = payload.get("tool_choice") if isinstance(payload, dict) else None
        mode, forced = tool_choice_mode({"tool_choice": choice}, specs)
        offered = specs if mode != "none" else None
        prompt = build_prompt(messages, tools=offered, tool_choice=choice, options=payload)
        prepared = await prepare_attachments(messages)
        if prepared.notes:
            prompt += "\n\nATTACHMENT NOTES:\n" + "\n".join(prepared.notes)
        self.stats["requests"] += 1
        plan = await self._usable_plan(cfg)
        if not plan:
            prepared.cleanup()
            self.stats["failed"] += 1
            raise self._cooling_error(cfg)
        use_tools = bool(offered)
        if stream and not use_tools:
            try:
                return await self._complete_stream(
                    cfg, public_model, model_id, prompt, plan,
                    files=prepared.paths, cleanup=prepared.cleanup,
                )
            except BaseException:
                prepared.cleanup()
                raise
        try:
            completion = await self._complete_json(
                cfg, public_model, model_id, prompt, plan, files=prepared.paths
            )
            if use_tools and completion.data is not None:
                finalize_tool_completion(completion.data, offered or [], mode, forced)
            if stream:
                return IiiCompletion(
                    stream=True,
                    chunks=completion_to_sse(completion.data or {}),
                    model=public_model,
                )
            return completion
        finally:
            prepared.cleanup()

    async def _complete_direct_json(
        self, cfg: IiiConfig, public_model: str, model_id: str, payload: dict[str, Any],
        plan: list[str | None],
    ) -> IiiCompletion:
        errors: list[str] = []
        client_error = ""
        window = max(0.0, float(cfg.limit_retry_window_s or 0.0))
        deadline = time.monotonic() + window
        current_plan: list[str | None] = list(plan)
        hedge_done = False
        while current_plan:
            round_errors: list[str] = []
            queue: list[str | None] = list(current_plan)
            rotations_left = max(0, int(cfg.rotate_max_per_request if cfg.rotate_max_per_request is not None else 2))
            index = 0
            # First round only: race the head of the plan concurrently.  The
            # winner (if any) is returned immediately; completed failures are
            # then processed exactly like sequential ones (cooldowns,
            # rotations) for the remaining queue.
            if not hedge_done:
                hedge_done = True
                width = self._hedge_width(cfg, queue)
                if width > 1:
                    head = queue[:width]
                    del queue[:width]
                    winner, failures, hedged_client = await self._hedged_direct_attempts_json(
                        cfg, model_id, payload, head,
                    )
                    if winner is not None:
                        proxy, data = winner
                        self._mark_success(proxy, cfg)
                        self._clear_quota_breaker()
                        self.stats["ok"] += 1
                        data = dict(data)
                        data["model"] = public_model
                        if "id" not in data:
                            data["id"] = "chatcmpl-" + uuid.uuid4().hex[:24]
                        if "object" not in data:
                            data["object"] = "chat.completion"
                        return IiiCompletion(stream=False, data=data, model=public_model)
                    if hedged_client:
                        client_error = hedged_client
                        for fproxy, ferr in failures:
                            errors.append(f"{fproxy or 'direct'}: {_strip_error_meta(ferr)}")
                        break
                    for fproxy, ferr in failures:
                        retry_after = _limit_wait(ferr, cfg.limit_cooldown_s)
                        self._mark_failure(cfg, fproxy, ferr, retry_after=retry_after)
                        errors.append(f"{fproxy or 'direct'}: {_strip_error_meta(ferr)}")
                        round_errors.append(ferr)
                        if (
                            fproxy is not None and rotations_left > 0
                            and (retry_after is not None or _is_rotation_transport_error(ferr))
                            and self._rotation_possible(cfg, fproxy)
                        ):
                            rotations_left -= 1
                            rotated = await self._maybe_rotate(cfg, fproxy)
                            if rotated:
                                queue.insert(0, rotated)
            while index < len(queue):
                proxy = queue[index]
                index += 1
                # Only the actual network attempt holds a work slot.  Queue
                # waits, limit-retry sleeps and route rotations do not, so a
                # backed-off request cannot starve healthy traffic.
                try:
                    sem = await self._acquire_slot(cfg)
                except IiiError:
                    self.stats["failed"] += 1
                    raise
                self.stats["attempts"] += 1
                self.stats["active"] += 1
                try:
                    data, error = await self._direct_attempt_json(cfg, model_id, payload, proxy)
                finally:
                    self.stats["active"] -= 1
                    sem.release()
                if data is not None:
                    self._mark_success(proxy, cfg)
                    self._clear_quota_breaker()
                    self.stats["ok"] += 1
                    data = dict(data)
                    data["model"] = public_model
                    if "id" not in data:
                        data["id"] = "chatcmpl-" + uuid.uuid4().hex[:24]
                    if "object" not in data:
                        data["object"] = "chat.completion"
                    return IiiCompletion(stream=False, data=data, model=public_model)
                if _is_client_error_text(error):
                    client_error = error
                    errors.append(f"{proxy or 'direct'}: {_strip_error_meta(error)}")
                    break
                retry_after = _limit_wait(error, cfg.limit_cooldown_s)
                self._mark_failure(cfg, proxy, error, retry_after=retry_after)
                errors.append(f"{proxy or 'direct'}: {_strip_error_meta(error)}")
                round_errors.append(error)
                if (
                    proxy is not None and rotations_left > 0
                    and (retry_after is not None or _is_rotation_transport_error(error))
                    and self._rotation_possible(cfg, proxy)
                ):
                    rotations_left -= 1
                    rotated = await self._maybe_rotate(cfg, proxy)
                    if rotated:
                        # Fresh egress or a new local WARP port: retry now.
                        queue.insert(index, rotated)
            if client_error:
                break
            if not round_errors or not all(_is_limit_error_text(err) for err in round_errors):
                break
            if window <= 0 or time.monotonic() >= deadline:
                break
            # Every exit just answered free-limit and no cooldown can expire
            # inside the window: stop here and let the breaker send later
            # requests straight to the per-IP providers.
            if (
                any(_is_account_quota_error_text(err) for err in round_errors)
                and self._quota_wait_is_futile(deadline)
            ):
                self._trip_quota_breaker(cfg, round_errors)
                break
            next_plan = await self._next_limit_retry_plan(cfg, deadline)
            if not next_plan:
                break
            current_plan = list(next_plan)
        if not client_error:
            # All opencode.ai exits failed (limits/transport): last resort is
            # the per-IP quota providers (buffered; streaming emulated).
            served = await self._ip_fallback_buffered(
                cfg, public_model, payload, False,
            )
            if served is not None:
                self.stats["ok"] += 1
                return served
        self.stats["failed"] += 1
        if client_error:
            raise IiiError(client_error)
        raise self._aggregate_error(cfg, errors)

    async def _direct_stream_events(
        self, cfg: IiiConfig, session: _DirectStreamSession, public_model: str,
    ) -> AsyncIterator[tuple[str, Any]]:
        """Normalise one upstream SSE response into ``chunk``/``error``/``done``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(cfg.timeout_s)
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                yield ("error", f"timeout after {cfg.timeout_s}s")
                return
            try:
                kind, value = await asyncio.wait_for(session.q.get(), timeout=remaining)
            except asyncio.TimeoutError:
                yield ("error", f"timeout after {cfg.timeout_s}s")
                return
            session.release_item()
            if kind in ("http_error", "exc"):
                yield ("error", str(value or "upstream stream failed"))
                return
            if kind == "end":
                yield ("done", None)
                return
            if kind != "line":
                continue
            line = (
                value.decode("utf-8", "replace").strip()
                if isinstance(value, (bytes, bytearray)) else str(value).strip()
            )
            if not line or line.startswith(":"):
                continue
            if not line.lower().startswith("data:"):
                continue
            payload_text = line[5:].strip()
            if payload_text == "[DONE]":
                yield ("done", None)
                return
            try:
                obj = json.loads(payload_text)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("error") and not obj.get("choices"):
                err = obj.get("error")
                if isinstance(err, dict):
                    message = str(err.get("message") or err.get("type") or "upstream stream error")
                    ekind = str(err.get("type") or err.get("code") or "")
                    retry_ms = err.get("retryAfterMs")
                    status = 429 if ("limit" in (ekind + message).lower() or "quota" in message.lower()) else None
                else:
                    message, ekind, retry_ms, status = str(err), "", None, None
                yield ("error", _encode_error_meta(message, status=status, retry_after_ms=retry_ms, kind=ekind))
                return
            obj["model"] = public_model
            yield ("chunk", obj)

    async def _hedged_direct_open_stream(
        self, cfg: IiiConfig, public_model: str, model_id: str, payload: dict[str, Any],
        proxies: list[str | None],
    ) -> tuple[tuple[str | None, dict[str, Any], AsyncIterator[tuple[str, Any]], Any, asyncio.Semaphore] | None,
               list[tuple[str | None, str]], str]:
        """Race stream opens; the first route to yield a chunk wins.

        Returns ``(winner, failures, client_error)`` where winner is
        ``(proxy, first_chunk, gen, session, semaphore)`` with the winner's
        work slot still held (the caller releases it when streaming ends).
        Every completed attempt returns its own semaphore explicitly, so
        loser accounting cannot drift.  Losing sessions are closed (killing
        their curl/worker thread) without recording cooldowns.
        """
        live_sessions: list[tuple[Any, Any]] = []

        async def open_one(proxy: str | None, sem: asyncio.Semaphore) -> tuple[str | None, dict[str, Any] | None, str, Any, Any, asyncio.Semaphore]:
            # Slot accounting lives here and only here: exactly one release
            # per acquired slot, on every exit path except a winning return
            # (whose slot the caller owns until streaming ends).
            self.stats["attempts"] += 1
            self.stats["active"] += 1
            body = _direct_body(payload, model_id, stream=True)
            body_bytes = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            session = _DirectStreamSession(cfg, body_bytes, proxy, self._next_identity())
            gen: Any = None
            won = False
            try:
                session.start()
                gen = self._direct_stream_events(cfg, session, public_model)
                # Register immediately so the finally block can close this
                # session even while the task is still blocked reading it.
                live_sessions.append((gen, session))
                async for kind, value in gen:
                    if kind == "chunk":
                        won = True
                        return proxy, value, "", gen, session, sem
                    if kind == "error":
                        return proxy, None, str(value), gen, session, sem
                    if kind == "done":
                        return proxy, None, "empty answer", gen, session, sem
                return proxy, None, "empty answer", gen, session, sem
            except BaseException:
                if gen is not None:
                    try:
                        await gen.aclose()
                    except Exception:
                        pass
                try:
                    await session.aclose()
                except Exception:
                    pass
                raise
            finally:
                if not won:
                    self.stats["active"] -= 1
                    sem.release()

        async def open_with_slot(proxy: str | None) -> Any:
            own = await self._acquire_slot(cfg)
            return await open_one(proxy, own)

        sem0 = await self._acquire_slot(cfg)
        tasks: list[asyncio.Task] = [asyncio.create_task(open_one(proxies[0], sem0))]
        for proxy in proxies[1:]:
            tasks.append(asyncio.create_task(open_with_slot(proxy)))

        winner: tuple[str | None, dict[str, Any], Any, Any, asyncio.Semaphore] | None = None
        failures: list[tuple[str | None, str]] = []
        client_error = ""
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    try:
                        proxy, chunk, error, gen, session, _sem = task.result()
                    except BaseException:
                        continue
                    if chunk is not None:
                        winner = (proxy, chunk, gen, session, _sem)
                        break
                    if _is_client_error_text(error):
                        client_error = error
                    failures.append((proxy, error))
                if winner is not None or client_error:
                    break
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            # Reap cancelled tasks with a short bounded wait.  open_one's
            # except path closes its own session and releases its slot
            # exactly once; awaiting session.aclose() serially here would
            # serialise on aclose()'s shielded worker wait (seconds per
            # loser) and reintroduce the hedge latency being removed.
            # Sessions whose tasks outlive this reap are closed by their
            # own except paths in the background (aclose is idempotent via
            # the closed flag the worker thread polls).
            if tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True), timeout=0.5,
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    pass
        if winner is not None:
            return winner, failures, client_error
        return None, failures, client_error

    async def _complete_direct_stream(
        self, cfg: IiiConfig, public_model: str, model_id: str, payload: dict[str, Any],
        plan: list[str | None],
    ) -> IiiCompletion:
        errors: list[str] = []
        client_error = ""
        window = max(0.0, float(cfg.limit_retry_window_s or 0.0))
        deadline = time.monotonic() + window
        current_plan: list[str | None] = list(plan)
        hedge_done = False
        while current_plan:
            round_errors: list[str] = []
            queue: list[str | None] = list(current_plan)
            rotations_left = max(0, int(cfg.rotate_max_per_request if cfg.rotate_max_per_request is not None else 2))
            index = 0
            # First round only: race the head of the plan concurrently; the
            # first route to yield a chunk commits exactly like a sequential
            # success below.  Completed failures then follow the normal
            # cooldown/rotation processing for the remaining queue.
            if not hedge_done:
                hedge_done = True
                width = self._hedge_width(cfg, queue)
                if width > 1:
                    head = queue[:width]
                    del queue[:width]
                    winner, failures, hedged_client = await self._hedged_direct_open_stream(
                        cfg, public_model, model_id, payload, head,
                    )
                    if winner is not None:
                        proxy, first_chunk, gen, session, sem = winner
                        self._mark_success(proxy, cfg)
                        self._clear_quota_breaker()
                        self.stats["ok"] += 1
                        assert gen is not None
                        chunk0 = first_chunk
                        stream_gen = gen
                        stream_session = session
                        released = {"done": False}

                        async def release_direct() -> None:
                            if released["done"]:
                                return
                            released["done"] = True
                            try:
                                await stream_gen.aclose()
                            except Exception:
                                pass
                            try:
                                await stream_session.aclose()
                            except Exception:
                                pass
                            self.stats["active"] -= 1
                            sem.release()

                        async def sse() -> AsyncIterator[bytes]:
                            try:
                                yield _sse_json(chunk0)
                                stream_error = ""
                                async for kind, value in stream_gen:
                                    if kind == "chunk" and isinstance(value, dict):
                                        yield _sse_json(value)
                                    elif kind == "error":
                                        stream_error = str(value)
                                    elif kind == "done":
                                        break
                                if stream_error:
                                    yield _sse_json({
                                        "error": {
                                            "type": "upstream_unavailable",
                                            "code": "III_STREAM_FAILED",
                                            "message": stream_error,
                                        }
                                    })
                                else:
                                    yield b"data: [DONE]\n\n"
                            finally:
                                await release_direct()

                        return IiiCompletion(
                            stream=True,
                            chunks=_CleanupStream(sse(), release_direct),
                            model=public_model,
                        )
                    if hedged_client:
                        client_error = hedged_client
                        for fproxy, ferr in failures:
                            errors.append(f"{fproxy or 'direct'}: {_strip_error_meta(ferr)}")
                        break
                    for fproxy, ferr in failures:
                        retry_after = _limit_wait(ferr, cfg.limit_cooldown_s)
                        self._mark_failure(
                            cfg, fproxy, ferr or "empty answer", retry_after=retry_after,
                        )
                        errors.append(f"{fproxy or 'direct'}: {_strip_error_meta(ferr or 'empty answer')}")
                        round_errors.append(ferr or "empty answer")
                        if (
                            fproxy is not None and rotations_left > 0
                            and (retry_after is not None or _is_rotation_transport_error(ferr))
                            and self._rotation_possible(cfg, fproxy)
                        ):
                            rotations_left -= 1
                            rotated = await self._maybe_rotate(cfg, fproxy)
                            if rotated:
                                queue.insert(0, rotated)
            while index < len(queue):
                proxy = queue[index]
                index += 1
                # A work slot is held only for the in-flight upstream attempt
                # (and, once committed, for the lifetime of the returned SSE
                # stream), never across limit retries or route rotations.
                try:
                    sem = await self._acquire_slot(cfg)
                except IiiError:
                    self.stats["failed"] += 1
                    raise
                self.stats["attempts"] += 1
                self.stats["active"] += 1
                body = _direct_body(payload, model_id, stream=True)
                body_bytes = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                session = _DirectStreamSession(cfg, body_bytes, proxy, self._next_identity())
                gen: AsyncIterator[tuple[str, Any]] | None = None
                first_chunk: dict[str, Any] | None = None
                error = ""
                try:
                    session.start()
                    gen = self._direct_stream_events(cfg, session, public_model)
                    try:
                        async for kind, value in gen:
                            if kind == "chunk":
                                first_chunk = value
                                break
                            if kind == "error":
                                error = str(value)
                                break
                            if kind == "done":
                                error = error or "empty answer"
                                break
                    except Exception as exc:
                        error = error or f"{exc.__class__.__name__}: {exc}"
                except BaseException:
                    # Cancellation (or an unexpected failure) before hand-off:
                    # always stop the worker and return the slot.
                    if gen is not None:
                        try:
                            await gen.aclose()
                        except Exception:
                            pass
                    try:
                        await session.aclose()
                    except Exception:
                        pass
                    self.stats["active"] -= 1
                    sem.release()
                    raise
                if first_chunk is None:
                    try:
                        if gen is not None:
                            try:
                                await gen.aclose()
                            except Exception:
                                pass
                        await session.aclose()
                    finally:
                        self.stats["active"] -= 1
                        sem.release()
                    if _is_client_error_text(error):
                        client_error = error
                        errors.append(f"{proxy or 'direct'}: {_strip_error_meta(error)}")
                        break
                    retry_after = _limit_wait(error, cfg.limit_cooldown_s)
                    self._mark_failure(
                        cfg, proxy, error or "empty answer", retry_after=retry_after,
                    )
                    errors.append(f"{proxy or 'direct'}: {_strip_error_meta(error or 'empty answer')}")
                    round_errors.append(error or "empty answer")
                    if (
                        proxy is not None and rotations_left > 0
                        and (retry_after is not None or _is_rotation_transport_error(error))
                        and self._rotation_possible(cfg, proxy)
                    ):
                        rotations_left -= 1
                        rotated = await self._maybe_rotate(cfg, proxy)
                        if rotated:
                            queue.insert(index, rotated)
                    continue
                # First upstream chunk arrived: commit to this route and stream.
                # The slot acquired above stays held until the SSE stream ends.
                self._mark_success(proxy, cfg)
                self._clear_quota_breaker()
                self.stats["ok"] += 1
                assert gen is not None
                chunk0 = first_chunk
                stream_gen = gen
                stream_session = session
                released = {"done": False}

                async def release_direct() -> None:
                    if released["done"]:
                        return
                    released["done"] = True
                    try:
                        await stream_gen.aclose()
                    except Exception:
                        pass
                    try:
                        await stream_session.aclose()
                    except Exception:
                        pass
                    self.stats["active"] -= 1
                    sem.release()

                async def sse() -> AsyncIterator[bytes]:
                    try:
                        yield _sse_json(chunk0)
                        stream_error = ""
                        async for kind, value in stream_gen:
                            if kind == "chunk" and isinstance(value, dict):
                                yield _sse_json(value)
                            elif kind == "error":
                                stream_error = str(value)
                            elif kind == "done":
                                break
                        if stream_error:
                            yield _sse_json({
                                "error": {
                                    "type": "upstream_unavailable",
                                    "code": "III_STREAM_FAILED",
                                    "message": stream_error,
                                }
                            })
                        else:
                            yield b"data: [DONE]\n\n"
                    finally:
                        await release_direct()

                return IiiCompletion(
                    stream=True,
                    chunks=_CleanupStream(sse(), release_direct),
                    model=public_model,
                )
            if client_error:
                break
            if not round_errors or not all(_is_limit_error_text(err) for err in round_errors):
                break
            if window <= 0 or time.monotonic() >= deadline:
                break
            if (
                any(_is_account_quota_error_text(err) for err in round_errors)
                and self._quota_wait_is_futile(deadline)
            ):
                self._trip_quota_breaker(cfg, round_errors)
                break
            next_plan = await self._next_limit_retry_plan(cfg, deadline)
            if not next_plan:
                break
            current_plan = list(next_plan)
        if not client_error:
            served = await self._ip_fallback_buffered(
                cfg, public_model, payload, True,
            )
            if served is not None:
                self.stats["ok"] += 1
                return served
        self.stats["failed"] += 1
        if client_error:
            raise IiiError(client_error)
        raise self._aggregate_error(cfg, errors)

    async def _complete_json(
        self, cfg: IiiConfig, public_model: str, model_id: str, prompt: str,
        plan: list[str | None], files: list[str] | None = None,
    ) -> IiiCompletion:
        errors: list[str] = []
        try:
            sem = await self._acquire_slot(cfg)
        except IiiError:
            self.stats["failed"] += 1
            raise
        self.stats["active"] += 1
        try:
            for proxy in plan:
                self.stats["attempts"] += 1
                result = await self._consume(cfg, prompt, model_id, proxy, files)
                if result.text:
                    self._mark_success(proxy, cfg)
                    self.stats["ok"] += 1
                    data = {
                        "id": "chatcmpl-" + uuid.uuid4().hex[:24],
                        "object": "chat.completion",
                        "created": int(time.time()),
                        "model": public_model,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": result.text}, "finish_reason": result.finish_reason}],
                        "usage": {"prompt_tokens": result.tokens_in, "completion_tokens": result.tokens_out, "total_tokens": result.tokens_in + result.tokens_out},
                    }
                    return IiiCompletion(stream=False, data=data, model=public_model)
                self._mark_failure(
                    cfg, proxy, result.error,
                    retry_after=_limit_wait(result.error, cfg.limit_cooldown_s),
                )
                errors.append(f"{proxy or 'direct'}: {_strip_error_meta(result.error)}")
        finally:
            self.stats["active"] -= 1
            sem.release()
        self.stats["failed"] += 1
        raise self._aggregate_error(cfg, errors)

    async def _complete_stream(
        self, cfg: IiiConfig, public_model: str, model_id: str, prompt: str,
        plan: list[str | None], files: list[str] | None = None,
        cleanup: Callable[[], None] | None = None,
    ) -> IiiCompletion:
        errors: list[str] = []
        try:
            sem = await self._acquire_slot(cfg)
        except IiiError:
            self.stats["failed"] += 1
            if cleanup is not None:
                cleanup()
            raise
        handed_off = False
        try:
            for proxy in plan:
                self.stats["attempts"] += 1
                gen = self.attempt_fn(cfg, prompt, model_id, proxy, files)
                first_text: str | None = None
                usage: dict[str, Any] = {}
                error = ""
                exhausted = False
                try:
                    while True:
                        try:
                            kind, value = await gen.__anext__()
                        except StopAsyncIteration:
                            exhausted = True
                            break
                        if kind == "text" and value:
                            first_text = str(value)
                            break
                        if kind == "error":
                            error = str(value)
                        elif kind == "usage" and isinstance(value, dict):
                            usage = value
                except Exception as exc:
                    error = error or f"{exc.__class__.__name__}: {exc}"
                    exhausted = True
                if first_text is None:
                    try:
                        await gen.aclose()
                    except Exception:
                        pass
                    self._mark_failure(
                        cfg, proxy, error or "empty answer",
                        retry_after=_limit_wait(error, cfg.limit_cooldown_s),
                    )
                    errors.append(f"{proxy or 'direct'}: {_strip_error_meta(error or 'empty answer')}")
                    continue
                # We have a first text part: commit to this attempt and stream the rest.
                self._mark_success(proxy, cfg)
                self.stats["ok"] += 1
                self.stats["active"] += 1
                completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
                created = int(time.time())

                def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
                    obj = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": public_model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    return f"data: {json.dumps(obj, separators=(',', ':'), ensure_ascii=False)}\n\n".encode("utf-8")

                released = {"done": False}

                async def release_stream() -> None:
                    if released["done"]:
                        return
                    released["done"] = True
                    try:
                        await gen.aclose()
                    except Exception:
                        pass
                    self.stats["active"] -= 1
                    sem.release()
                    if cleanup is not None:
                        cleanup()

                async def sse() -> AsyncIterator[bytes]:
                    finish_reason = "stop"
                    try:
                        yield chunk({"role": "assistant", "content": ""})
                        yield chunk({"content": first_text})
                        stream_error = ""
                        if not exhausted:
                            try:
                                async for kind, value in gen:
                                    if kind == "text" and value:
                                        yield chunk({"content": str(value)})
                                    elif kind == "error":
                                        stream_error = str(value)
                                    elif kind == "usage" and isinstance(value, dict):
                                        finish_reason = _finish_reason(str(value.get("reason") or "stop"))
                            except Exception as exc:
                                stream_error = f"{exc.__class__.__name__}: {exc}"
                        if stream_error:
                            payload = {"error": {"type": "upstream_unavailable", "code": "III_STREAM_FAILED", "message": stream_error}}
                            yield f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")
                        else:
                            yield chunk({}, finish_reason)
                            yield b"data: [DONE]\n\n"
                    finally:
                        await release_stream()

                handed_off = True
                return IiiCompletion(
                    stream=True,
                    chunks=_CleanupStream(sse(), release_stream),
                    model=public_model,
                )
        except BaseException:
            if not handed_off:
                sem.release()
                if cleanup is not None:
                    cleanup()
            raise
        sem.release()
        self.stats["failed"] += 1
        if cleanup is not None:
            cleanup()
        raise self._aggregate_error(cfg, errors)

    # --------------------------------------------------------------- health
    async def health(self) -> dict[str, Any]:
        cfg = self.config_loader()
        self._merge_state(cfg)
        exits: list[dict[str, Any]] = []
        now = time.time()
        urls = effective_exits(cfg)
        # Probe all exits concurrently: serial probes would exceed the
        # relay's /health deadline once the pool has a handful of exits.
        if urls:
            results = await asyncio.gather(*(self._probe_route(cfg, url) for url in urls))
        else:
            results = []
        for url, up in zip(urls, results):
            host, port = _host_port(url)
            exits.append({"url": url, "up": up, "host": host, "port": port})
        cooldowns = self.cooldowns()
        catalog_info = self.catalog.describe()
        script = direct_rotate_script(cfg)
        curl_path = curl_impersonate_path(cfg)
        return {
            "enabled": cfg.effective_enabled,
            "transport": "cli" if not self._uses_direct(cfg) else "direct",
            "chat_url": direct_chat_url(cfg),
            "exit_pool": {
                "policy": cfg.exit_policy,
                "weights": dict(cfg.exit_weights),
                "preferred": self._preferred_exit or "",
                "last_exit": self._last_exit or "",
            },
            "identity": {
                "rotate_headers": bool(cfg.rotate_headers),
                "user_agent": cfg.direct_user_agent or DIRECT_USER_AGENT,
                "curl_impersonate": str(curl_path) if curl_path is not None else "",
                "curl_impersonate_target": _curl_target(cfg, 0) if curl_path is not None else "",
                "curl_impersonate_targets": list(cfg.curl_impersonate_targets),
            },
            "limit_retry": {
                "window_s": cfg.limit_retry_window_s,
                "interval_s": cfg.limit_retry_interval_s,
            },
            "double_layer_script": cfg.double_layer_script,
            "auto_egress": managed_state(),
            "rotation": {
                "enabled": bool(cfg.rotate_on_limit),
                "auto_egress": bool(cfg.auto_egress),
                "script": str(script) if script is not None else "",
                "include_warp": bool(cfg.include_warp),
                "include_tor": bool(cfg.include_tor),
                "tor_socks": cfg.tor_socks_url,
                "tor_control": cfg.tor_control_url,
                "include_usque": bool(cfg.include_usque),
                "usque_exits": list(cfg.usque_exits),
                "min_interval_s": cfg.rotate_min_interval_s,
                "max_per_request": cfg.rotate_max_per_request,
                "timeout_s": cfg.rotate_timeout_s,
            },
            "ip_fallback": self.ip_fallback_status(cfg),
            "direct_user_agent": cfg.direct_user_agent or DIRECT_USER_AGENT,
            "cli": cfg.cli,
            "cli_exists": cfg.cli_exists,
            "profile": cfg.profile,
            "work": cfg.work,
            "exits": exits,
            "cooldowns": cooldowns,
            "direct_available": now >= self._cooldowns.get("direct", 0.0),
            "models": catalog_info,
            "stats": dict(self.stats),
            "max_parallel": cfg.max_parallel,
            "timeout_s": cfg.timeout_s,
            "max_queue": cfg.max_queue,
            "queue_timeout_s": cfg.queue_timeout_s,
            "queue": {
                "waiting": self._waiting,
                "max_queue": cfg.max_queue,
                "timeout_s": cfg.queue_timeout_s,
            },
            "limit_cooldown_s": cfg.limit_cooldown_s,
        }

    async def test(self, model: str | None = None, proxy: str | None = None) -> dict[str, Any]:
        """Run a tiny ``say ok`` completion, optionally through one exit."""
        cfg = self.config_loader()
        public = model or (III_PREFIX + (self.catalog.default_id() or ""))
        model_id = self.catalog.resolve_id(public)
        if not model_id:
            return {
                "ok": False,
                "text": "",
                "error": f"model {model or '(default)'} is not in the III catalog",
                "model": None,
                "proxy": proxy,
                "duration_s": 0.0,
            }
        started = time.time()
        if self._uses_direct(cfg):
            payload = {"messages": [{"role": "user", "content": "say ok"}]}
            result = IiiResult(text="", error="no route available")
            if proxy is not None:
                data, error = await self._direct_attempt_json(cfg, model_id, payload, proxy)
                text = _direct_message_text(data)
                result = IiiResult(text=text, error="" if text else (error or "empty answer"), proxy=proxy)
            else:
                plan = await self._plan_for_request(cfg)
                queue: list[str | None] = list(plan)
                rotations_left = max(0, int(cfg.rotate_max_per_request if cfg.rotate_max_per_request is not None else 2))
                index = 0
                while index < len(queue):
                    candidate = queue[index]
                    index += 1
                    self.stats["attempts"] += 1
                    data, error = await self._direct_attempt_json(cfg, model_id, payload, candidate)
                    text = _direct_message_text(data)
                    if text:
                        self._mark_success(candidate, cfg)
                        result = IiiResult(text=text, proxy=candidate)
                        break
                    retry_after = _limit_wait(error, cfg.limit_cooldown_s)
                    self._mark_failure(
                        cfg, candidate, error or "empty answer", retry_after=retry_after,
                    )
                    result = IiiResult(text="", error=error or "empty answer", proxy=candidate)
                    if (
                        retry_after is not None and candidate is not None and rotations_left > 0
                        and self._rotation_possible(cfg, candidate)
                    ):
                        rotations_left -= 1
                        if await self._maybe_rotate(cfg, candidate):
                            queue.insert(index, candidate)
            return {
                "ok": bool(result.text),
                "text": result.text,
                "error": result.error,
                "model": model_id,
                "proxy": result.proxy,
                "duration_s": round(time.time() - started, 2),
            }
        prompt = build_prompt([{"role": "user", "content": "say ok"}])
        if proxy is not None:
            result = await self._consume(cfg, prompt, model_id, proxy)
        else:
            plan = await self._usable_plan(cfg)
            result = IiiResult(text="", error="no route available")
            for candidate in plan:
                self.stats["attempts"] += 1
                result = await self._consume(cfg, prompt, model_id, candidate)
                if result.text:
                    self._mark_success(candidate, cfg)
                    break
                self._mark_failure(
                    cfg, candidate, result.error,
                    retry_after=_limit_wait(result.error, cfg.limit_cooldown_s),
                )
        return {
            "ok": bool(result.text),
            "text": result.text,
            "error": result.error,
            "model": model_id,
            "proxy": result.proxy,
            "duration_s": round(time.time() - started, 2),
        }


def _host_port(url: str) -> tuple[str, int]:
    try:
        parts = urlsplit(url if "://" in url else "http://" + url)
        return str(parts.hostname or ""), int(parts.port or (443 if parts.scheme == "https" else 80))
    except Exception:
        return "", 0


def _finish_reason(reason: str) -> str:
    return {"stop": "stop", "length": "length", "tool-calls": "tool_calls", "tool_calls": "tool_calls", "error": "stop"}.get(reason, "stop")


ERROR_META_RE = re.compile(r"\s*\[iii:([^\]]*)\]\s*$")
LIMIT_WORDS = ("usage limit", "rate limit", "too many requests", "quota", "free usage")


def _strip_error_meta(text: str) -> str:
    return ERROR_META_RE.sub("", str(text or "")).strip()


def _parse_error_meta(text: str) -> dict[str, str]:
    match = ERROR_META_RE.search(str(text or ""))
    if not match:
        return {}
    out: dict[str, str] = {}
    for pair in match.group(1).split(";"):
        if "=" in pair:
            key, value = pair.split("=", 1)
            out[key.strip()] = value.strip()
    return out


def _encode_error_meta(
    message: str,
    *,
    status: Any = None,
    retry_after_ms: Any = None,
    kind: str = "",
) -> str:
    """Attach machine-readable HTTP/quota metadata to a CLI error message."""
    clean = " ".join(str(message or "upstream error").split())[:400]
    parts: list[str] = []
    if status is not None:
        try:
            parts.append(f"status={int(float(status))}")
        except (TypeError, ValueError):
            pass
    if retry_after_ms is not None:
        try:
            ms = int(float(retry_after_ms))
            if ms > 0:
                parts.append(f"retry_after_ms={ms}")
        except (TypeError, ValueError):
            pass
    if kind:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(kind)).strip("-")
        if safe:
            parts.append(f"kind={safe[:60]}")
    if not parts:
        return clean
    return f"{clean} [iii:{';'.join(parts)}]"


def _format_cli_error_event(err: Any) -> str:
    """Turn the CLI ``{"type":"error","error":{...}}`` payload into a string."""
    if not isinstance(err, dict):
        return _encode_error_meta(str(err or "upstream error"))
    message = str(err.get("message") or "upstream error")
    response = err.get("response") if isinstance(err.get("response"), dict) else {}
    status = err.get("status")
    if status is None:
        status = response.get("status")
    retry_ms = err.get("retryAfterMs")
    if retry_ms is None:
        retry_ms = err.get("retry_after_ms")
    if retry_ms is None:
        body = response.get("body")
        if isinstance(body, str) and body:
            found = re.search(r'"retryAfterMs"\s*:\s*(\d+(?:\.\d+)?)', body)
            if found:
                retry_ms = found.group(1)
            if status is None:
                status = 429 if "FreeUsageLimitError" in body or "rate limit" in body.lower() else None
    kind = str(err.get("type") or err.get("code") or "")
    return _encode_error_meta(message, status=status, retry_after_ms=retry_ms, kind=kind)


def _retry_after_from_text(text: str) -> float | None:
    meta = _parse_error_meta(text)
    for key, factor in (("retry_after_ms", 1.0 / 1000.0), ("retry_after_s", 1.0)):
        raw = meta.get(key)
        if raw:
            try:
                value = float(raw) * factor
                if value > 0:
                    return max(1.0, value)
            except ValueError:
                pass
    raw_text = str(text or "")
    found = re.search(r'"retryAfterMs"\s*:\s*(\d+(?:\.\d+)?)', raw_text)
    if found:
        return max(1.0, float(found.group(1)) / 1000.0)
    found = re.search(r"(?i)\bretry[-_ ]?after\s*[:=]\s*(\d+(?:\.\d+)?)", raw_text)
    if found:
        return max(1.0, float(found.group(1)))
    return None


def _is_limit_error_text(text: str) -> bool:
    low = str(text or "").lower()
    meta = _parse_error_meta(text)
    if meta.get("status") == "429":
        return True
    if meta.get("kind", "").lower().endswith(("free-limit", "rate-limit", "quota")):
        return True
    return any(word in low for word in LIMIT_WORDS)


def _is_account_quota_error_text(text: str) -> bool:
    """True for opencode.ai free-bucket exhaustion errors.

    These are the ``FreeUsageLimitError`` / "Free usage limit reached"
    responses: the exit that produced them is cooling down, and when every
    exit in the pool answers this way the pool is exhausted right now.
    Generic 429/rate-limit errors stay transport-scoped (a fresh exit may
    help them).
    """
    low = str(text or "").lower()
    if "freeusagelimiterror" in low or "free usage limit" in low:
        return True
    kind = _parse_error_meta(text).get("kind", "").lower()
    if kind == "free-limit" or kind.endswith("provider.free-limit"):
        return True
    return "free-limit" in kind and ("free usage" in low or "freeusagelimit" in low)


def _limit_wait(error: str, default: float = 300.0) -> float | None:
    """Cooldown seconds for a failed attempt, honouring upstream Retry-After."""
    retry_after = _retry_after_from_text(error)
    if retry_after is not None:
        return retry_after
    if _is_limit_error_text(error):
        return float(default)
    return None


def classify_iii_error(exc: Exception | str) -> tuple[int, str, str, str, float | None]:
    """Map an III failure to ``(http_status, code, type, message, retry_after_s)``."""
    detail = str(exc)
    low = detail.lower()
    retry_after = getattr(exc, "retry_after_s", None)
    if retry_after is None:
        retry_after = _retry_after_from_text(detail)
    if getattr(exc, "busy", False) or "queue is full" in low or "queue wait timed out" in low:
        if retry_after is None:
            retry_after = 1.0
        return (
            429,
            "rate_limit_exceeded",
            "rate_limit_error",
            "the III queue is full; retry shortly",
            float(retry_after),
        )
    if getattr(exc, "limit", False) or _is_limit_error_text(detail):
        return (
            429,
            "rate_limit_exceeded",
            "rate_limit_error",
            "free usage limit reached or the upstream refused the request",
            float(retry_after) if retry_after is not None else 300.0,
        )
    if not getattr(exc, "limit", False) and _is_client_error_text(detail):
        try:
            upstream_status = int(_parse_error_meta(detail).get("status") or 400)
        except (TypeError, ValueError):
            upstream_status = 400
        return (
            upstream_status,
            "invalid_request",
            "invalid_request_error",
            "the III upstream rejected the request",
            retry_after,
        )
    if "disabled" in low:
        return 503, "iii_disabled", "service_unavailable", "the III engine is disabled", retry_after
    if "not in the iii catalog" in low or "no exit route" in low or "cooling down" in low:
        return (
            503,
            "iii_unavailable",
            "service_unavailable",
            "the III upstream is temporarily unavailable",
            retry_after,
        )
    return 503, "iii_unavailable", "upstream_error", "the III upstream refused the request", retry_after


# ----------------------------------------------------------------- runtime
class IiiRuntime:
    """Bundle shared by the gateway and the standalone relay process."""

    def __init__(self, catalog: IiiCatalog | None = None, engine: IiiEngine | None = None) -> None:
        self.catalog = catalog or IiiCatalog()
        self.engine = engine or IiiEngine(self.catalog)
        self.refresh_task: asyncio.Task[None] | None = None

    def enabled(self) -> bool:
        return IiiConfig.load().effective_enabled

    async def startup(self) -> None:
        if not self.enabled():
            return
        await self.catalog.ensure_loaded()
        if self.refresh_task is None:
            self.refresh_task = asyncio.create_task(self._refresh_loop(), name="gretong-iii-refresh")

    async def _refresh_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                try:
                    if self.enabled():
                        await self.catalog.refresh_if_stale()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
        except asyncio.CancelledError:
            return

    async def shutdown(self) -> None:
        if self.refresh_task is not None:
            self.refresh_task.cancel()
            try:
                await self.refresh_task
            except Exception:
                pass
            self.refresh_task = None
