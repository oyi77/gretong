"""Combo routing: rotate or stick across an ordered list of models."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from .config import Combo, Config


@dataclass
class Plan:
    combo: str
    models: list[str]
    primary: str


class ComboRouter:
    """Stateful round-robin over combos.

    A combo with ``rotate=False`` always starts from its first model.  With
    ``rotate=True`` the starting index advances by ``sticky`` every request so
    a sticky value of 1 rotates on every call, 2 keeps each model for two calls
    in a row, and so on.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cursor: dict[str, int] = {}
        self._calls: dict[str, int] = {}

    def reset(self) -> None:
        with self._lock:
            self._cursor.clear()
            self._calls.clear()

    def cursor(self, combo: str) -> int:
        with self._lock:
            return self._cursor.get(combo, 0)

    def plan(self, combo: Combo) -> Plan:
        models = [m for m in combo.models if m]
        if not models:
            return Plan(combo=combo.name, models=[], primary="")
        if not combo.rotate or len(models) == 1:
            primary = models[0]
            ordered = list(models)
        else:
            sticky = max(1, int(combo.sticky or 1))
            with self._lock:
                calls = self._calls.get(combo.name, 0)
                start = self._cursor.get(combo.name, 0) % len(models)
                self._calls[combo.name] = calls + 1
                if (calls + 1) % sticky == 0:
                    self._cursor[combo.name] = (start + 1) % len(models)
            primary = models[start]
            ordered = models[start:] + models[:start]
        return Plan(combo=combo.name, models=ordered, primary=primary)

    def next_model(self, combo: Combo) -> str:
        return self.plan(combo).primary


def find_combo(config: Config, name: str) -> Combo | None:
    """Accept ``name`` or ``@grt/name`` and return the matching combo."""
    plain = name[len("@grt/"):] if name.startswith("@grt/") else name
    for combo in config.combos:
        if combo.name == plain or f"@grt/{combo.name}" == name:
            return combo
    return None


def combo_public_name(combo: Combo) -> str:
    return f"@grt/{combo.name}"
