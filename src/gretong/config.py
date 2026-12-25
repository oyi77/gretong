"""Persistent configuration (store/config.json) and helpers."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import ensure_home, logs_dir, store_dir

# Internal marker used when the relay forwards a remote caller's request to a
# sibling gateway: the caller's messages are the whole context, so the gateway
# must not fold in this machine's local prompt modes.
PASSTHROUGH_HEADER = "X-Gretong-Context"
PASSTHROUGH_VALUE = "passthrough"


@dataclass
class Combo:
    name: str
    models: list[str] = field(default_factory=list)
    rotate: bool = True
    sticky: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "models": list(self.models),
            "rotate": self.rotate,
            "sticky": self.sticky,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Combo":
        return cls(
            name=str(data.get("name", "")),
            models=[str(m) for m in data.get("models", [])],
            rotate=bool(data.get("rotate", True)),
            sticky=int(data.get("sticky", 1) or 1),
        )


@dataclass
class Config:
    port: int = 20218
    farming_enabled: bool = True
    caveman: str = "off"
    rtk: bool = False
    ponytail: str = "off"
    models: list[str] = field(default_factory=list)
    combos: list[Combo] = field(default_factory=list)
    iii_fallback_models: list[str] = field(default_factory=list)
    # Reverse lane: III models the gateway tries when a Workers AI request
    # fails because the account pool is empty or cooling down.  The legacy
    # single ``workers_fallback_model`` string is still accepted (and may be a
    # comma-separated list).
    workers_fallback_model: str = ""
    workers_fallback_models: list[str] = field(default_factory=list)

    @classmethod
    def path(cls) -> Path:
        return store_dir() / "config.json"

    @classmethod
    def load(cls, create: bool = True) -> "Config":
        ensure_home()
        path = cls.path()
        if not path.exists():
            cfg = cls()
            if create:
                cfg.save()
            return cfg
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        combos: list[Combo] = []
        for item in raw.get("combos", []) or []:
            if isinstance(item, dict) and item.get("name"):
                combos.append(Combo.from_dict(item))
        fallback = [
            str(m).strip() for m in (raw.get("iii_fallback_models", []) or [])
            if str(m).strip()
        ]
        env_fallback = os.environ.get("GRETONG_III_FALLBACK")
        if env_fallback is not None:
            fallback = [part.strip() for part in env_fallback.split(",") if part.strip()]
        workers_fallback = str(raw.get("workers_fallback_model") or "").strip()
        env_workers_fallback = os.environ.get("GRETONG_WORKERS_FALLBACK")
        if env_workers_fallback is not None:
            workers_fallback = env_workers_fallback.strip()
        workers_fallbacks = [
            str(m).strip() for m in (raw.get("workers_fallback_models") or [])
            if str(m).strip()
        ] if isinstance(raw.get("workers_fallback_models"), list) else []
        env_workers_fallbacks = os.environ.get("GRETONG_WORKERS_FALLBACKS")
        if env_workers_fallbacks is not None:
            workers_fallbacks = [part.strip() for part in env_workers_fallbacks.split(",") if part.strip()]
        cfg = cls(
            port=int(raw.get("port", 20218) or 20218),
            farming_enabled=bool(raw.get("farming_enabled", True)),
            caveman=str(raw.get("caveman", "off") or "off"),
            rtk=bool(raw.get("rtk", False)),
            ponytail=str(raw.get("ponytail", "off") or "off"),
            models=[str(m) for m in raw.get("models", []) or []],
            combos=combos,
            iii_fallback_models=fallback,
            workers_fallback_model=workers_fallback,
            workers_fallback_models=workers_fallbacks,
        )
        return cfg

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "port": self.port,
            "farming_enabled": self.farming_enabled,
            "caveman": self.caveman,
            "rtk": self.rtk,
            "ponytail": self.ponytail,
            "models": list(self.models),
            "combos": [c.to_dict() for c in self.combos],
        }
        # Keep the on-disk shape unchanged for installs that do not use it.
        if self.iii_fallback_models:
            out["iii_fallback_models"] = list(self.iii_fallback_models)
        if self.workers_fallback_model:
            out["workers_fallback_model"] = self.workers_fallback_model
        if self.workers_fallback_models:
            out["workers_fallback_models"] = list(self.workers_fallback_models)
        return out

    def save(self) -> None:
        ensure_home()
        path = self.path()
        data = json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def combo(self, name: str) -> Combo | None:
        for c in self.combos:
            if c.name == name:
                return c
        return None


def diag_log(event: str, klass: str = "none", status: int = 0,
             latency_ms: int = 0, attempts: int = 1, fp: str | None = None) -> None:
    """Append one diagnostic line to logs/diag-YYYY-MM-DD.log."""
    ensure_home()
    if fp is None:
        fp = f"{(int(time.time() * 1000) ^ (hash(event) & 0xFFFFFF)) & 0xFFFFFF:06x}"
    day = time.strftime("%Y-%m-%d")
    line = (
        f"event={event} class={klass} status={status} latency_ms={latency_ms} "
        f"attempts={attempts} fp={fp}\n"
    )
    try:
        with open(logs_dir() / f"diag-{day}.log", "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
