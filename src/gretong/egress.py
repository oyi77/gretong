"""Exit routes: proxy rotation, WARP slots and network burn tracking.

Routes come from, in order:

1. ``GRETONG_PROXIES`` (comma-separated proxy URLs)
2. ``{GRETONG_HOME}/proxies.txt`` (one proxy URL per line, ``#`` comments)
3. WARP wireproxy SOCKS5 slots under ``{GRETONG_HOME}/warp`` (``*.conf`` with
   a ``[socks5] BindAddress`` entry, typically ``127.0.0.1:25344`` ...)
4. the direct connection
5. live local exits published by the egress supervisor in
   ``{GRETONG_HOME}/egress/state.json`` (Tor and usque), consulted only when
   direct is cooling or burned.

A route that fails an egress probe (``https://api.ipify.org`` with fallbacks)
is parked for a cooldown window; the direct connection is never parked for a
probe failure.  Networks that were already burned are skipped.  When every
usable non-direct route is cooling down the configured rotate script
(``GRETONG_ROTATE_SCRIPT`` or ``warp/rotate.ps1``) is invoked to ask for fresh
WARP endpoints, then the rotated route is cleared and probed again.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

import aiohttp

from . import __version__
from .paths import ensure_home, home_dir, proxies_file, store_dir, warp_dir
from .storelock import exclusive

USER_AGENT = f"gretong/{__version__}"
PROBE_URLS = [
    "https://api.ipify.org",
    "https://api64.ipify.org",
    "https://ifconfig.me/ip",
    "https://checkip.amazonaws.com",
    "https://ipv4.icanhazip.com",
]
PROBE_URL = PROBE_URLS[0]
ROUTE_COOLDOWN_S = 180.0
NETWORK_COOLDOWN_S = 6 * 3600.0
# Wall-clock budget for one rotation script run; the child is killed and
# reaped when it expires or the caller is cancelled.
ROTATE_TIMEOUT_S = 90.0

try:  # optional dependency for SOCKS5 routes
    from aiohttp_socks import ProxyConnector as _ProxyConnector  # type: ignore
except Exception:  # pragma: no cover - optional
    _ProxyConnector = None


def normalize_proxy_url(url: str) -> str:
    """Return a proxy URL accepted by aiohttp-socks and Chrome.

    ``socks5h://`` (remote DNS) is normalised to ``socks5://``: aiohttp-socks
    enables remote resolution with ``rdns=True`` and Chromium always resolves
    hostnames through SOCKS5.  ``socks4a://`` is similarly folded into
    ``socks4://``.
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme in ("socks5h", "socks5", "socks"):
        scheme = "socks5"
    elif scheme in ("socks4a", "socks4"):
        scheme = "socks4"
    elif scheme in ("https", "http"):
        scheme = "http"
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    auth = ""
    if parts.username:
        auth = parts.username
        if parts.password:
            auth += ":" + parts.password
        auth += "@"
    netloc = auth + host
    if parts.port:
        netloc += f":{parts.port}"
    path = parts.path or ""
    query = f"?{parts.query}" if parts.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def _proxy_endpoint(raw: str) -> tuple[str, str, int]:
    normalized = normalize_proxy_url(raw)
    if not normalized:
        return ("direct", "", 0)
    parts = urlsplit(normalized)
    scheme = parts.scheme.lower()
    kind = "socks5" if scheme.startswith("socks5") else ("socks4" if scheme.startswith("socks4") else "http")
    return (kind, (parts.hostname or "").lower(), int(parts.port or 0))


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

    @property
    def port(self) -> int:
        if self.is_direct:
            return 0
        try:
            return int(urlsplit(self.url).port or 0)
        except Exception:
            return 0

    @property
    def endpoint(self) -> tuple[str, str, int]:
        if self.is_direct:
            return ("direct", "", 0)
        return _proxy_endpoint(self.url)

    @property
    def browser_proxy(self) -> str | None:
        """Proxy URL for Chrome (``None`` for the direct route)."""
        return normalize_proxy_url(self.url) if not self.is_direct else None

    def to_dict(self) -> dict[str, Any]:
        return {"url": self.url, "kind": self.kind, "label": self.label, "cooling_until": self.cooling_until, "last_error": self.last_error, "ip": self.ip}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Route":
        url = str(raw.get("url") or "")
        if url:
            url = normalize_proxy_url(url)
        return cls(
            url=url,
            kind=str(raw.get("kind") or ("direct" if not url else ("socks5" if url.startswith("socks5") else "http"))),
            label=str(raw.get("label") or url or "direct"),
            cooling_until=float(raw.get("cooling_until") or 0.0),
            last_error=str(raw.get("last_error") or ""),
            ip=str(raw.get("ip") or ""),
        )

    def available(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.cooling_until <= now


def parse_proxy(url: str) -> Route:
    raw = (url or "").strip()
    if not raw:
        return Route()
    normalized = normalize_proxy_url(raw)
    kind, host, port = _proxy_endpoint(normalized)
    label = f"{kind}://{host}:{port}" if port else f"{kind}://{host}"
    return Route(url=normalized, kind=kind, label=label)


class BurnStore:
    """store/burned.json — routes, networks and observations that failed."""

    def __init__(self, directory: Path | None = None) -> None:
        ensure_home()
        self.dir = directory or store_dir()
        self.path = self.dir / "burned.json"

    def _preserve_corrupt(self) -> None:
        """Keep a copy of an unparseable burned.json before it is replaced."""
        backup = self.path.with_name(self.path.name + ".corrupt")
        try:
            if backup.exists():
                return
            backup.write_bytes(self.path.read_bytes())
        except OSError:
            pass

    def load(self) -> dict[str, Any]:
        base: dict[str, Any] = {"routes": {}, "networks": {}, "observed": {}}
        if not self.path.exists():
            return base
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self._preserve_corrupt()
            return base
        if not isinstance(raw, dict):
            self._preserve_corrupt()
            return base
        for key in base:
            value = raw.get(key)
            if isinstance(value, dict):
                base[key] = value
        # Normalise legacy v3 entries where the value is a bare expiry epoch or
        # a plain string (old ``observed`` mapped slot -> ip).
        for ip, value in list(base["networks"].items()):
            if isinstance(value, (int, float)):
                base["networks"][ip] = {"until": float(value), "reason": "legacy burn", "at": 0.0}
            elif isinstance(value, str):
                base["networks"][ip] = {"until": 0.0, "reason": value, "at": 0.0}
        for label, value in list(base["routes"].items()):
            if isinstance(value, (int, float)):
                base["routes"][label] = {"until": float(value), "reason": "legacy burn", "at": 0.0}
        for key, value in list(base["observed"].items()):
            if isinstance(value, str):
                base["observed"][key] = {"ip": value, "at": 0.0}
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
        with exclusive(self.path):
            data = self.load()
            data["observed"][route.ip] = {"route": route.label, "at": time.time()}
            self.save(data)

    def burn_route(self, route: Route, reason: str, seconds: float = ROUTE_COOLDOWN_S, burn_network: bool = True) -> None:
        with exclusive(self.path):
            data = self.load()
            now = time.time()
            data["routes"][route.label] = {"until": now + seconds, "reason": reason[:300], "at": now}
            if burn_network and route.ip:
                data["networks"][route.ip] = {"until": now + NETWORK_COOLDOWN_S, "reason": reason[:300], "at": now}
            self.save(data)

    def park_route(self, route: Route, reason: str, seconds: float = ROUTE_COOLDOWN_S) -> None:
        """Temporarily cool a route without marking its network burned."""
        if route.is_direct:
            return
        with exclusive(self.path):
            data = self.load()
            now = time.time()
            data["routes"][route.label] = {"until": now + seconds, "reason": reason[:300], "at": now}
            self.save(data)

    def clear_route(self, route: Route) -> None:
        """Remove a parked/burned route entry (used after WARP rotation)."""
        with exclusive(self.path):
            data = self.load()
            changed = False
            if route.label in data["routes"]:
                del data["routes"][route.label]
                changed = True
            port = route.port
            if port:
                endpoints = {f"{route.kind}://{route.endpoint[1]}:{port}"}
                for label in [k for k in data["routes"] if k in endpoints]:
                    del data["routes"][label]
                    changed = True
            if changed:
                self.save(data)

    def route_burned(self, route: Route, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        data = self.load()
        entry = data["routes"].get(route.label)
        if isinstance(entry, dict) and float(entry.get("until", 0) or 0) > now:
            return True
        if isinstance(entry, (int, float)) and float(entry) > now:
            return True
        if route.ip:
            net = data["networks"].get(route.ip)
            if isinstance(net, dict) and float(net.get("until", 0) or 0) > now:
                return True
            if isinstance(net, (int, float)) and float(net) > now:
                return True
        return False

    def network_burned(self, ip: str, now: float | None = None) -> bool:
        if not ip:
            return False
        now = time.time() if now is None else now
        entry = self.load()["networks"].get(ip)
        if isinstance(entry, dict):
            return float(entry.get("until", 0) or 0) > now
        if isinstance(entry, (int, float)):
            return float(entry) > now
        return False

    def prune(self) -> None:
        now = time.time()
        with exclusive(self.path):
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
            if any(r.is_direct for r in routes):
                routes = [r for r in routes if not r.is_direct]
            unique = _dedupe_routes(routes)
            unique.append(Route())
            return unique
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
        unique = _dedupe_routes(routes)
        unique.append(Route())
        # Keep direct ahead of the supervisor's Tor/usque exits: direct is the
        # proven sign-up path while it is usable, and those exits are only
        # fallbacks once direct is cooled/burned and stale proxies/WARP are dead.
        try:
            from .egress_supervisor import managed_exit_urls

            managed = [parse_proxy(url) for url in managed_exit_urls() if url]
        except Exception:
            managed = []
        seen = {route.endpoint for route in unique if not route.is_direct}
        for route in managed:
            if route.is_direct or route.endpoint in seen:
                continue
            seen.add(route.endpoint)
            unique.append(route)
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

    def probe_urls(self) -> list[str]:
        raw = os.environ.get("GRETONG_PROBE_URLS", "").strip()
        if raw:
            urls = [u.strip() for u in raw.split(",") if u.strip()]
            if urls:
                return urls
        return list(PROBE_URLS)

    def session(self, route: Route, timeout: aiohttp.ClientTimeout | None = None) -> aiohttp.ClientSession:
        """Create an aiohttp session bound to ``route`` when possible."""
        timeout = timeout or aiohttp.ClientTimeout(total=60, connect=15)
        if route.is_direct:
            return aiohttp.ClientSession(timeout=timeout)
        url = normalize_proxy_url(route.url)
        kind = route.kind
        if url.startswith("socks"):
            kind = "socks5" if url.startswith("socks5") else "socks4"
        elif url.startswith("http"):
            kind = "http"
        if kind == "http":
            return aiohttp.ClientSession(timeout=timeout, proxy=url, proxy_headers={"User-Agent": USER_AGENT})
        if kind.startswith("socks"):
            if _ProxyConnector is None:
                raise RuntimeError("SOCKS routes need the optional 'aiohttp-socks' package")
            return aiohttp.ClientSession(timeout=timeout, connector=_ProxyConnector.from_url(url, rdns=True))
        return aiohttp.ClientSession(timeout=timeout, proxy=url)

    async def probe(self, route: Route, timeout_s: float = 12.0) -> tuple[bool, str]:
        """Ask an IP echo service which address ``route`` exits from."""
        self.stats["probes"] += 1
        timeout = aiohttp.ClientTimeout(total=timeout_s, connect=8)
        ip = ""
        last_error = ""
        try:
            async with self.session(route, timeout) as session:
                for url in self.probe_urls():
                    try:
                        async with session.get(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/plain"}) as resp:
                            if resp.status >= 400:
                                last_error = f"probe answered {resp.status}"
                                continue
                            text = (await resp.text()).strip()
                    except Exception as exc:
                        last_error = str(exc)[:200]
                        continue
                    ip = _parse_probe_ip(text)
                    if ip:
                        break
                    last_error = "probe returned no address"
        except Exception as exc:
            last_error = str(exc)[:200]
        if not ip:
            self.stats["probe_failures"] += 1
            route.last_error = (last_error or "probe failed")[:200]
            if not route.is_direct:
                # A probe failure only parks the local route: the exit network
                # may still be healthy, so do not burn its IP for 6 hours.
                self.burn_store.park_route(route, f"probe failed: {route.last_error}")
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

    async def rotate(self, target: Route | None = None) -> bool:
        script = self.rotate_script()
        if script is None:
            return False
        if target is None or target.is_direct or not target.port:
            target = next((r for r in self.load_routes() if not r.is_direct), None)
        if script.suffix.lower() == ".ps1" and (target is None or target.is_direct or not target.port):
            return False
        async with self._rotate_lock:
            if time.time() - self._last_rotate < 5.0:
                return False
            self._last_rotate = time.time()
            self.stats["rotations"] += 1
            argv = _script_argv(script, target)
            proc: asyncio.subprocess.Process | None = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=ROTATE_TIMEOUT_S)
                ok = proc.returncode == 0
            except BaseException as exc:
                # Timeout or cancellation must not leave the rotation child
                # running in the background.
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
            if ok and target is not None and not target.is_direct:
                self.burn_store.clear_route(target)
                target.cooling_until = 0.0
                target.last_error = ""
            return ok

    async def ensure_route(self) -> Route | None:
        """Return a usable route, probing candidates and rotating if needed."""
        failed_non_direct: list[Route] = []
        for route in self.available_routes():
            ok, _ip = await self.probe(route)
            if not ok:
                if not route.is_direct:
                    failed_non_direct.append(route)
                continue
            if route.ip and self.burn_store.network_burned(route.ip):
                if not route.is_direct:
                    self.burn_store.park_route(route, "exit network already burned")
                    failed_non_direct.append(route)
                continue
            return route
        target = failed_non_direct[0] if failed_non_direct else None
        if await self.rotate(target):
            cleared = target
            for route in self.available_routes():
                if cleared is not None and route.label == cleared.label:
                    route.cooling_until = 0.0
                ok, _ip = await self.probe(route)
                if not ok:
                    continue
                if route.ip and self.burn_store.network_burned(route.ip):
                    if not route.is_direct:
                        self.burn_store.park_route(route, "exit network already burned")
                    continue
                return route
        return None


def _dedupe_routes(routes: Iterable[Route]) -> list[Route]:
    """Deduplicate routes by endpoint (kind, host, port), keeping order."""
    seen: set[tuple[str, str, int]] = set()
    unique: list[Route] = []
    for route in routes:
        if route.is_direct:
            continue
        endpoint = route.endpoint
        if endpoint in seen:
            continue
        seen.add(endpoint)
        unique.append(route)
    return unique


def _script_argv(script: Path, target: Route | None = None) -> list[str]:
    suffix = script.suffix.lower()
    if suffix == ".ps1":
        argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        if target is not None and not target.is_direct and target.port:
            argv += ["-PortArg", str(target.port)]
            if target.ip:
                argv += ["-BurnedArg", target.ip]
        return argv
    if suffix == ".py":
        argv = [sys.executable, str(script)]
        if target is not None and not target.is_direct and target.port:
            argv += [str(target.port)]
        return argv
    argv = [str(script)]
    if target is not None and not target.is_direct and target.port:
        argv += [str(target.port)]
    return argv


def _parse_probe_ip(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    if "{" in raw:
        try:
            data = json.loads(raw)
            ip = str(data.get("ip", "")).strip()
            if _looks_like_ip(ip):
                return ip
        except Exception:
            pass
    ip = raw.split()[0] if raw.split() else ""
    return ip if _looks_like_ip(ip) else ""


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
