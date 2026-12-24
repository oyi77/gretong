"""Update checks against the GitHub release feed.

``update.json`` caches the newest tag that was observed::

    {"latest":"1.0.3"}
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import aiohttp

from . import __version__, APP_NAME
from .paths import ensure_home, update_file

RELEASES_URL = os.environ.get("GRETONG_RELEASES_URL", "https://api.github.com/repos/TkgJamuKeliling/gretong/releases/latest")
USER_AGENT = f"{APP_NAME}/{__version__}"
CACHE_TTL_S = 6 * 3600.0


def load_cache() -> dict[str, Any]:
    path = update_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_cache(data: dict[str, Any]) -> None:
    ensure_home()
    path = update_file()
    fd, tmp = tempfile.mkstemp(prefix=".update-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def parse_version(tag: str) -> tuple[int, ...]:
    cleaned = str(tag or "").strip().lstrip("vV")
    parts: list[int] = []
    for piece in cleaned.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer(candidate: str, current: str = __version__) -> bool:
    return parse_version(candidate) > parse_version(current)


async def fetch_latest(timeout_s: float = 6.0) -> str | None:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s, connect=4)) as session:
            async with session.get(RELEASES_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json(content_type=None)
    except Exception:
        return None
    tag = str((data or {}).get("tag_name") or "").strip()
    return tag or None


async def refresh_update_cache_async() -> None:
    cache = load_cache()
    if cache.get("latest") and time.time() - float(cache.get("checked_at", 0) or 0) < CACHE_TTL_S:
        return
    tag = await fetch_latest()
    latest = tag.lstrip("vV") if tag else str(cache.get("latest") or __version__)
    save_cache({"latest": latest, "checked_at": time.time()})


def check_update_blocking(timeout_s: float = 8.0) -> tuple[str | None, str | None]:
    """Return (latest, error) synchronously; falls back to the cache."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        tag = asyncio.run(fetch_latest(timeout_s))
    else:  # pragma: no cover - inside an event loop
        return str(load_cache().get("latest") or "") or None, None
    if tag:
        save_cache({"latest": tag.lstrip("vV"), "checked_at": time.time()})
        return tag, None
    cached = load_cache().get("latest")
    return (str(cached) if cached else None), "could not reach the release feed"


def run_update(check_only: bool = False) -> int:
    latest, error = check_update_blocking()
    current = __version__
    if error:
        print(f"gretong {current}: {error}")
        return 1
    if not latest:
        print(f"gretong {current}: no release information available")
        return 1
    latest_clean = latest.lstrip("vV")
    if not is_newer(latest_clean, current):
        print(f"gretong {current} is up to date")
        return 0
    if check_only:
        print(f"gretong {latest_clean} is available (current {current})")
        print("run 'gretong update' to upgrade")
        return 0
    print(f"gretong {latest_clean} is available (current {current})")
    print("upgrade with:")
    print("  pip install --upgrade --force-reinstall git+https://github.com/TkgJamuKeliling/gretong.git")
    print("  (or download the installer from https://github.com/TkgJamuKeliling/gretong/releases/latest)")
    return 0
