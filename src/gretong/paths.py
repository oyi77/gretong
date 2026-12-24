"""Filesystem layout for a gretong home directory."""

from __future__ import annotations

import os
from pathlib import Path


def home_dir() -> Path:
    raw = os.environ.get("GRETONG_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gretong"


def store_dir() -> Path:
    return home_dir() / "store"


def logs_dir() -> Path:
    return home_dir() / "logs"


def warp_dir() -> Path:
    return home_dir() / "warp"


def proxies_file() -> Path:
    return home_dir() / "proxies.txt"


def pid_file() -> Path:
    return home_dir() / "gretong.pid"


def update_file() -> Path:
    return home_dir() / "update.json"


def ensure_home() -> None:
    store_dir().mkdir(parents=True, exist_ok=True)
    logs_dir().mkdir(parents=True, exist_ok=True)
