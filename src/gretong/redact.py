"""Secret redaction for logs and diagnostics."""

from __future__ import annotations

import re

_EMAIL = re.compile(r"([A-Za-z0-9._%+-])([A-Za-z0-9._%+-]*)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_TOKEN = re.compile(r"\b(cfut_[A-Za-z0-9_-]{4})[A-Za-z0-9_-]+")
_BEARER = re.compile(r"(Bearer\s+)([A-Za-z0-9._~+/=-]{6,})", re.IGNORECASE)
_HEXID = re.compile(r"\b([0-9a-f]{6})[0-9a-f]{26,}\b", re.IGNORECASE)


def mask_email(value: str) -> str:
    m = _EMAIL.fullmatch(value.strip())
    if not m:
        return value
    first, _, domain = m.groups()
    return f"{first}***@{domain}"


def redact(text: str) -> str:
    """Mask e-mail addresses, API tokens, bearer headers and long hex ids."""
    if not text:
        return text
    out = _EMAIL.sub(lambda m: f"{m.group(1)}***@{m.group(3)}", text)
    out = _TOKEN.sub(lambda m: f"{m.group(1)}…", out)
    out = _BEARER.sub(lambda m: f"{m.group(1)}***", out)
    out = _HEXID.sub(lambda m: f"{m.group(1)}…", out)
    return out
