"""Exit routes: proxy rotation, WARP slots and network burn tracking.

Routes come from, in order:

1. ``GRETONG_PROXIES`` (comma-separated proxy URLs)
2. ``{GRETONG_HOME}/proxies.txt`` (one proxy URL per line, ``#`` comments)
3. WARP wireproxy SOCKS5 slots under ``{GRETONG_HOME}/warp`` (``*.conf`` with
   a ``[socks5] BindAddress`` entry, typically ``127.0.0.1:25344`` ...)
4. the direct connection, always last.

A route that fails a probe (``https://api6.ipify.org``) or gets the site's
"refused every exit route" response is parked for a cooldown window.  When all
non-direct routes are cooling down the configured rotate script
(``GRETONG_ROTATE_SCRIPT`` or ``warp/rotate.ps1``) is invoked once to ask for
fresh WARP endpoints.  Networks that were already burned are skipped.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

import aiohttp

from . import __version__
from .paths import ensure_home, home_dir, proxies_file, store_dir, warp_dir

USER_AGENT = f"gretong/{__version__}"
PROBE_URL = "https://api6.ipify.org"
ROUTE_COOLDOWN_S = 180.0
NETWORK_COOLDOWN_S = 6 * 3600.0

try:  # optional dependency for SOCKS5 routes
    from aiohttp_socks import ProxyConnector as _ProxyConnector  # type: ignore
except Exception:  # pragma: no cover - optional
    _ProxyConnector = None


@dataclass
class Route:
    url: str = ""            # "" means direct
    kind: str = "direct"     # direct | http | socks5 | socks4
    label: str = "direct"
    cooling_until: float = 0.0
    last_error: str = ""
    ip: str = ""

    @property
    def is_direct(self) -> bool:
        return not self.url

    def to_dict(self) -> dict[str, Any]:
        return {"url": self.url, "kind": self.kind, "label": self.label, "cooling_until": self.cooling_until, "last_error": self.last_error, "ip": self.ip}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Route":
        return cls(
            url=str(raw.get("url") or ""),
            kind=str(raw.get("kind") or ("direct" if not raw.get("url") else "http")),
            label=str(raw.get("label") or raw.get("url") or "direct"),
            cooling_until=float(raw.get("cooling_until") or 0.0),
            last_error=str(raw.get("last_error") or ""),
            ip=str(raw.get("ip") or ""),
        )

    def available(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.cooling_until <= now


def parse_proxy(url: str) -> Route:
    raw = url.strip()
    if not raw:
        return Route()
    if "://" not in raw:
        raw = "http://" + raw
    scheme = urlsplit(raw).scheme.lower()
    if scheme.startswith("socks5"):
        kind = "socks5"
    elif scheme.startswith("socks"):
        kind = "socks4"
    else:
        kind = "http"
    return Route(url=raw, kind=kind, label=f"{kind}://{urlsplit(raw).hostname}:{urlsplit(raw).port or ''}".rstrip(":"))


class BurnStore:
    """store/burned.json — routes, networks and observations that failed."""

    def __init__(self, directory: Path | None = None) -> None:
        ensure_home()
        self.dir = directory or store_dir()
        self.path = self.dir / "burned.json"

    def load(self) -> dict[str, Any]:
        base: dict[str, Any] = {"routes": {}, "networks": {}, "observed": {}}
        if not self.path.exists():
            return base
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return base
        if isinstance(raw, dict):
            for key in base:
                if isinstance(raw.get(key), dict):
                    base[key] = raw[key]
        return base

    def save(self, data: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".burned-", suffix=".json", dir=str(self.dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, separators=(",", ":"))
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def observe(self, route: Route) -> None:
        if not route.ip:
            return
        data = self.load()
        data["observed"][route.ip] = {"route": route.label, "at": time.time()}
        self.save(data)

    def burn_route(self, route: Route, reason: str, seconds: float = ROUTE_COOLDOWN_S) -> None:
        data = self.load()
        now = time.time()
        data["routes"][route.label] = {"until": now + seconds, "reason": reason[:300], "at": now}
        if route.ip:
            data["networks"][route.ip] = {"until": now + NETWORK_COOLDOWN_S, "reason": reason[:300], "at": now}
        self.save(data)

    def route_burned(self, route: Route, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        data = self.load()
        entry = data["routes"].get(route.label)
        if isinstance(entry, dict) and float(entry.get("until", 0) or 0) > now:
            return True
        if route.ip:
            net = data["networks"].get(route.ip)
            if isinstance(net, dict) and float(net.get("until", 0) or 0) > now:
                return True
        return False

    def network_burned(self, ip: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        entry = self.load()["networks"].get(ip)
        return isinstance(entry, dict) and float(entry.get("until", 0) or 0) > now

    def prune(self) -> None:
        now = time.time()
        data = self.load()
        for key in ("routes", "networks"):
            data[key] = {k: v for k, v in data[key].items() if isinstance(v, dict) and float(v.get("until", 0) or 0) > now}
        data["observed"] = {k: v for k, v in data["observed"].items() if isinstance(v, dict) and now - float(v.get("at", 0) or 0) < 7 * 86400}
        self.save(data)


_BIND_RE = re.compile(r"^\s*BindAddress\s*=\s*(\S+)\s*$", re.IGNORECASE)


def _warp_routes() -> list[Route]:
    routes: list[Route] = []
    wdir = warp_dir()
    if not wdir.is_dir():
        return routes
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
            if in_socks:
                m = _BIND_RE.match(line)
                if m:
                    hostport = m.group(1)
                    if hostport.startswith("0.0.0.0:"):
                        hostport = "127.0.0.1:" + hostport.rsplit(":", 1)[1]
                    routes.append(Route(url=f"socks5://{hostport}", kind="socks5", label=f"warp/{conf.stem}"))
                    break
    return routes


class Egress:
    """Route pool shared by the farmer."""

    def __init__(self, burn: BurnStore | None = None, routes: list[Route] | None = None) -> None:
        self.burn_store = burn or BurnStore()
        self._explicit = routes
        self._rotate_lock = asyncio.Lock()
        self._last_rotate = 0.0
        self.stats = {"probes": 0, "probe_failures": 0, "rotations": 0}

    def load_routes(self) -> list[Route]:
        if self._explicit is not None:
            routes = [Route.from_dict(r.to_dict()) for r in self._explicit]
            if not any(r.is_direct for r in routes):
                routes.append(Route())
            return routes
        routes: list[Route] = []
        env = os.environ.get("GRETONG_PROXIES", "").strip()
        if env:
            for item in re.split(r"[,\s]+", env):
                if item.strip():
                    routes.append(parse_proxy(item))
        path = proxies_file()
        if path.exists():
            try:
                for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        routes.append(parse_proxy(line))
            except OSError:
                pass
        routes.extend(_warp_routes())
        # De-duplicate by label while keeping order.
        seen: set[str] = set()
        unique: list[Route] = []
        for route in routes:
            if route.label not in seen:
                seen.add(route.label)
                unique.append(route)
        unique.append(Route())
        return unique

    def available_routes(self) -> list[Route]:
        now = time.time()
        out = []
        for route in self.load_routes():
            if not route.available(now):
                continue
            if self.burn_store.route_burned(route, now):
                continue
            out.append(route)
        return out

    def pick(self, index: int = 0) -> Route:
        routes = self.available_routes()
        if not routes:
            return Route()
        return routes[index % len(routes)]

    def session(self, route: Route, timeout: aiohttp.ClientTimeout | None = None) -> aiohttp.ClientSession:
        """Create an aiohttp session bound to ``route`` when possible."""
        timeout = timeout or aiohttp.ClientTimeout(total=60, connect=15)
        if route.is_direct:
            return aiohttp.ClientSession(timeout=timeout)
        if route.kind == "http":
            return aiohttp.ClientSession(timeout=timeout, proxy=route.url, proxy_headers={"User-Agent": USER_AGENT})
        if route.kind.startswith("socks"):
            if _ProxyConnector is None:
                raise RuntimeError("SOCKS routes need the optional 'aiohttp-socks' package")
            return aiohttp.ClientSession(timeout=timeout, connector=_ProxyConnector.from_url(route.url))
        return aiohttp.ClientSession(timeout=timeout, proxy=route.url)

    async def probe(self, route: Route, timeout_s: float = 12.0) -> tuple[bool, str]:
        """Ask api6.ipify.org which IP the route exits from."""
        self.stats["probes"] += 1
        timeout = aiohttp.ClientTimeout(total=timeout_s, connect=8)
        try:
            async with self.session(route, timeout) as session:
                async with session.get(PROBE_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"probe answered {resp.status}")
                    text = (await resp.text()).strip()
        except Exception as exc:
            self.stats["probe_failures"] += 1
            route.last_error = str(exc)[:200]
            self.burn_store.burn_route(route, f"probe failed: {route.last_error}")
            return False, ""
        ip = text.split()[0] if text.split() else ""
        if not _looks_like_ip(ip) and "{" in text:
            try:
                ip = str(json.loads(text).get("ip", ""))
            except Exception:
                pass
        if not ip:
            self.stats["probe_failures"] += 1
            route.last_error = "probe returned no address"
            self.burn_store.burn_route(route, route.last_error)
            return False, ""
        route.ip = ip
        self.burn_store.observe(route)
        return True, ip

    # ------------------------------------------------------------ rotation
    def rotate_script(self) -> Path | None:
        raw = os.environ.get("GRETONG_ROTATE_SCRIPT", "").strip()
        if raw and Path(raw).exists():
            return Path(raw)
        for candidate in (home_dir() / "rotate.ps1", warp_dir() / "rotate.ps1", home_dir() / "rotate.sh"):
            if candidate.exists():
                return candidate
        return None

    async def rotate(self) -> bool:
        script = self.rotate_script()
        if script is None:
            return False
        async with self._rotate_lock:
            if time.time() - self._last_rotate < 5.0:
                return False
            self._last_rotate = time.time()
            self.stats["rotations"] += 1
            try:
                proc = await asyncio.create_subprocess_exec(*_script_argv(script), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(proc.wait(), timeout=90)
                return proc.returncode == 0
            except Exception:
                return False

    async def ensure_route(self) -> Route | None:
        """Return a usable route, probing candidates and rotating if needed."""
        for route in self.available_routes():
            ok, _ip = await self.probe(route)
            if ok:
                return route
        if await self.rotate():
            for route in self.available_routes():
                ok, _ip = await self.probe(route)
                if ok:
                    return route
        return None


def _script_argv(script: Path) -> list[str]:
    suffix = script.suffix.lower()
    if suffix == ".ps1":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    if suffix == ".py":
        return [sys.executable, str(script)]
    return [str(script)]


def _looks_like_ip(value: str) -> bool:
    parts = value.split(".")
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        return True
    return ":" in value and all(c in "0123456789abcdefABCDEF:" for c in value)


def route_summary(routes: Iterable[Route]) -> str:
    routes = list(routes)
    proxies = [r for r in routes if not r.is_direct]
    if not proxies:
        return "direct connection only; write proxy URLs to " + str(proxies_file()) + " to farm past the first network cap"
    kinds: dict[str, int] = {}
    for r in proxies:
        kinds[r.kind] = kinds.get(r.kind, 0) + 1
    detail = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
    return f"{len(proxies)} proxy route(s) ({detail}) plus direct fallback"
