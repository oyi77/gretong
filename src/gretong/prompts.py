"""System-prompt compression modes: caveman, rtk and ponytail.

Each mode appends a short directive to the system prompt of the upstream
request.  ``off`` disables the mode.  The directives are deliberately literal:
they tell the model how to answer, they never change the user's request.
"""

from __future__ import annotations

from typing import Any

CAVEMAN_PROMPTS = {
    "lite": "Answer in short, direct sentences; no preamble.",
    "full": "Answer telegraphically: strip conjunctions, filler, and status phrases.",
    "ultra": "Answer in maximum compression: one word when one word is enough; no filler, no status phrases.",
}

PONYTAIL_PROMPTS = {
    "lite": "Prefer the smallest change that works.",
    "full": "Prefer minimal, boring code; skip unrequested abstractions and speculative features.",
    "ultra": "Change only what was asked. No extra files, no refactors, no commentary on unchanged code.",
}

RTK_PROMPT = (
    "Reply in terse technical shorthand: facts only, bullet points, no restating the question. "
    "Keep exact identifiers, paths and error messages verbatim."
)

VALID_MODES = ("off", "lite", "full", "ultra")


def normalize_mode(value: Any) -> str:
    if value is True:
        return "full"
    text = str(value or "off").strip().lower()
    return text if text in VALID_MODES else "off"


def directives(caveman: str = "off", rtk: bool = False, ponytail: str = "off") -> list[str]:
    out: list[str] = []
    cav = CAVEMAN_PROMPTS.get(normalize_mode(caveman))
    if cav:
        out.append(cav)
    if rtk:
        out.append(RTK_PROMPT)
    pony = PONYTAIL_PROMPTS.get(normalize_mode(ponytail))
    if pony:
        out.append(pony)
    return out


def apply_to_messages(
    messages: list[dict[str, Any]],
    caveman: str = "off",
    rtk: bool = False,
    ponytail: str = "off",
) -> list[dict[str, Any]]:
    """Return a copy of ``messages`` with the active directives applied.

    Directives are appended to the first system message, or inserted as a new
    system message at the front when none exists.
    """
    extra = directives(caveman, rtk, ponytail)
    if not extra:
        return [dict(m) for m in messages]
    block = "\n".join(extra)
    result: list[dict[str, Any]] = []
    applied = False
    for msg in messages:
        item = dict(msg)
        if not applied and item.get("role") == "system":
            content = item.get("content")
            if isinstance(content, str):
                item["content"] = f"{content}\n\n{block}" if content.strip() else block
            elif isinstance(content, list):
                item["content"] = [*content, {"type": "text", "text": block}]
            else:
                item["content"] = block
            applied = True
        result.append(item)
    if not applied:
        result.insert(0, {"role": "system", "content": block})
    return result
