"""Model catalog (store/catalog.json).

The catalog maps the public gretong model name (``@grt/<short>``) to an
upstream offer tagged with the lane slot that can serve it:

    {
      "@grt/qwen3.8-27b": {"slot": 1, "raw": "@cf/qwen/qwen3.8-27b"},
      ...
    }

The upstream feed is an OpenAI-style ``{"data": [{"id": "@cf/..."}]}`` list
(optionally wrapped in Cloudflare's ``{"success": true, "result": [...]}``
envelope).  Offers are grouped by family so that the four account slots can
spread the load.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .paths import ensure_home, store_dir

PREFIX = "@grt/"
UPSTREAM_PREFIX = "@cf/"

# Known-good default offers, used to seed an empty catalog so a fresh install
# has something to show before the first successful upstream model refresh.
DEFAULT_OFFERS: list[tuple[str, int]] = [
    ("@cf/qwen/qwen3.8-27b", 1),
    ("@cf/google/gemma-4-26b-a4b-it", 2),
]

_FAMILY_SLOT = {
    "qwen": 1,
    "meta": 2,
    "llama": 2,
    "google": 3,
    "gemma": 3,
    "mistral": 4,
    "deepseek": 4,
}


@dataclass
class Offer:
    slot: int
    raw: str

    def to_dict(self) -> dict[str, Any]:
        return {"slot": int(self.slot), "raw": self.raw}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Offer":
        return cls(slot=int(raw.get("slot", 1) or 1), raw=str(raw.get("raw", "")))


def short_name(raw: str) -> str:
    """``@cf/qwen/qwen3.8-27b`` -> ``@grt/qwen3.8-27b``."""
    name = raw.strip()
    if name.startswith(PREFIX):
        return name
    if name.startswith(UPSTREAM_PREFIX):
        name = name[len(UPSTREAM_PREFIX):]
    elif "/" in name and name.split("/", 1)[0] in ("@cf", "@hf", "cf"):
        name = name.split("/", 1)[1]
    # Drop the publisher segment when present (qwen/qwen3.8-27b).
    if "/" in name:
        tail = name.rsplit("/", 1)[1]
        if tail:
            name = tail
    return PREFIX + name


def raw_name(display: str) -> str:
    name = display.strip()
    if name.startswith(PREFIX):
        return UPSTREAM_PREFIX + name[len(PREFIX):]
    return name


def _slot_for(raw: str) -> int:
    inner = raw.lower()
    for key, slot in _FAMILY_SLOT.items():
        if key in inner:
            return slot
    return 1


class Catalog:
    def __init__(self, directory: Path | None = None) -> None:
        ensure_home()
        self.dir = directory or store_dir()
        self.path = self.dir / "catalog.json"

    def load(self) -> dict[str, Offer]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        items = raw.get("models", raw) if isinstance(raw, dict) else raw
        offers: dict[str, Offer] = {}
        if isinstance(items, dict):
            for name, value in items.items():
                if not isinstance(value, dict):
                    continue
                offer = Offer.from_dict(value)
                if offer.raw:
                    offers[str(name)] = offer
        elif isinstance(items, list):
            for value in items:
                if isinstance(value, dict) and value.get("raw"):
                    offers[short_name(str(value.get("name") or value["raw"]))] = Offer.from_dict(value)
        return offers

    def save(self, offers: dict[str, Offer]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {name: offer.to_dict() for name, offer in sorted(offers.items())}
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".catalog-", suffix=".json", dir=str(self.dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def seed(self) -> dict[str, Offer]:
        """Create the catalog from the built-in defaults when it is empty."""
        offers = self.load()
        if offers:
            return offers
        offers = {short_name(raw): Offer(slot=slot, raw=raw) for raw, slot in DEFAULT_OFFERS}
        self.save(offers)
        return offers

    def ingest(self, model_ids: Iterable[str]) -> dict[str, Offer]:
        """Merge an upstream model list into the catalog and persist it."""
        offers = self.load()
        for raw in model_ids:
            raw = str(raw or "").strip()
            if not raw:
                continue
            if not raw.startswith(UPSTREAM_PREFIX):
                raw = UPSTREAM_PREFIX + raw.lstrip("@").removeprefix("cf/").lstrip("/")
            name = short_name(raw)
            if name not in offers:
                offers[name] = Offer(slot=_slot_for(raw), raw=raw)
        self.save(offers)
        return offers

    def get(self, name: str) -> Offer | None:
        offers = self.load()
        if name in offers:
            return offers[name]
        if not name.startswith(PREFIX):
            alt = PREFIX + name
            if alt in offers:
                return offers[alt]
        if name.startswith(PREFIX):
            # Allow lookup by raw upstream id as well (e.g. @cf/...).
            for offer in offers.values():
                if offer.raw == name or short_name(offer.raw) == name:
                    return offer
        return None

    def known_count(self) -> int:
        return len(self.load())

    def raw_for(self, name: str) -> str | None:
        offer = self.get(name)
        return offer.raw if offer else None


def stale(path: Path, max_age_s: float) -> bool:
    try:
        return (time.time() - path.stat().st_mtime) > max_age_s
    except OSError:
        return True


def parse_model_ids(payload: Any) -> list[str]:
    """Extract model ids from the various upstream model-list envelopes."""
    if isinstance(payload, dict):
        for key in ("result", "data", "models", "result_info"):
            value = payload.get(key)
            if isinstance(value, list):
                return _ids_from_list(value)
            if isinstance(value, dict):
                nested = parse_model_ids(value)
                if nested:
                    return nested
        if isinstance(payload.get("id"), str):
            return [payload["id"]]
        return []
    if isinstance(payload, list):
        return _ids_from_list(payload)
    return []


def _ids_from_list(items: Iterable[Any]) -> list[str]:
    ids: list[str] = []
    for item in items:
        if isinstance(item, str):
            ids.append(item)
        elif isinstance(item, dict):
            value = item.get("id") or item.get("name") or item.get("model")
            if isinstance(value, str) and value:
                ids.append(value)
    return ids


def clean_model_inputs(models: Iterable[str]) -> list[str]:
    """Normalise user supplied model lists for combos.

    Keep ``@grt/`` names and combos as-is; bare names that match a catalog
    entry are expanded to ``@grt/<short>``.  III aliases (``iii/<id>``,
    ``opencode/<id>``, ``oc/<id>``) become ``@grt/iii/<id>``.
    """
    offers = Catalog().load()
    out: list[str] = []
    for model in models:
        name = str(model).strip()
        if not name:
            continue
        if name.startswith(("iii/", "opencode/", "oc/")):
            inner = name.split("/", 1)[1].split("#", 1)[0].strip()
            if inner:
                name = "@grt/iii/" + inner
            out.append(name)
            continue
        if not name.startswith(PREFIX):
            if name in offers:
                name = PREFIX + name
            elif "/" not in name:
                try:
                    from .iii import IiiCatalog

                    resolved = IiiCatalog().resolve_id(name)
                except Exception:
                    resolved = None
                if resolved:
                    name = "@grt/iii/" + resolved
        out.append(name)
    return out
