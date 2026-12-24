"""Disposable-mailbox lanes used by the account farmer.

Four independent provider families are supported:

``fmail``        fmail.men  (``/v1/random``, ``/v1/inbox/<user>?domain=``)
``mailtm``       mail.tm    (``/domains``, ``/accounts``, ``/token``, ``/messages``)
``mailgw``       mail.gw    (same shape as mail.tm)
``guerrilla``    guerrillamail.com (``/ajax.php?f=get_email_address`` ...)
``tempapi``      self-hosted/generic ``/api/v1/domains`` + ``/api/v1/inboxes`` +
                 ``/api/v1/mail/list?recipient=`` + ``/api/v1/mail/getHtml?region=``

Providers are tried in order, domains that refuse mail are cooled down, and a
per-slot state file ``store/mail-<slot>.json`` remembers which domains were
refused or quarantined::

    {"refused_at": {"domain": 1700000000.0}, "domains": [...],
     "cooled": {"domain": 1700000000.0}, "quarantined": {"domain": 1700000000.0}}
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from . import __version__
from .paths import ensure_home, store_dir

USER_AGENT = f"gretong/{__version__}"
DEFAULT_COOL_SECONDS = 6 * 3600.0


class MailboxError(RuntimeError):
    pass


class MailboxRefused(MailboxError):
    """The provider/domain refused the request; try another lane."""


class MailboxNoMail(MailboxError):
    """No confirmation mail arrived before the timeout."""


# --------------------------------------------------------------------- store
class MailStore:
    def __init__(self, slot: int, directory: Path | None = None) -> None:
        ensure_home()
        self.slot = slot
        self.dir = directory or store_dir()
        self.path = self.dir / f"mail-{slot}.json"

    def load(self) -> dict[str, Any]:
        base: dict[str, Any] = {"refused_at": {}, "domains": [], "cooled": {}, "quarantined": {}}
        if not self.path.exists():
            return base
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return base
        if isinstance(raw, dict):
            for key in base:
                if key in raw and isinstance(raw[key], type(base[key])):
                    base[key] = raw[key]
        return base

    def save(self, data: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".mail-", suffix=".json", dir=str(self.dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _update(self, fn) -> dict[str, Any]:
        data = self.load()
        fn(data)
        self.save(data)
        return data

    def remember_domains(self, domains: list[str]) -> None:
        self._update(lambda d: d.__setitem__("domains", sorted(set(d["domains"]) | set(domains))))

    def refuse(self, domain: str) -> None:
        def fn(d: dict[str, Any]) -> None:
            now = time.time()
            d["refused_at"][domain] = now
            d["cooled"][domain] = now + DEFAULT_COOL_SECONDS
        self._update(fn)

    def cool(self, domain: str, seconds: float = DEFAULT_COOL_SECONDS) -> None:
        self._update(lambda d: d["cooled"].__setitem__(domain, time.time() + seconds))

    def quarantine(self, domain: str, seconds: float = 24 * 3600.0) -> None:
        self._update(lambda d: d["quarantined"].__setitem__(domain, time.time() + seconds))

    def available(self, domain: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        data = self.load()
        cooled = float(data["cooled"].get(domain, 0) or 0)
        quarantined = float(data["quarantined"].get(domain, 0) or 0)
        return cooled <= now and quarantined <= now

    def available_domains(self, domains: list[str]) -> list[str]:
        return [d for d in domains if self.available(d)]


# ------------------------------------------------------------------ parsing
_CODE_RE = re.compile(r"\b(\d{6})\b")
_HEX_CODE_RE = re.compile(r"\b([0-9a-f]{6})\b", re.IGNORECASE)
_LINK_RE = re.compile(r"https?://[^\s\"'<>]+")


def extract_verification(text: str) -> tuple[str, str]:
    """Return ``(code, link)`` found in a confirmation mail body."""
    body = text or ""
    code = ""
    link = ""
    for m in _CODE_RE.finditer(body):
        code = m.group(1)
        break
    if not code:
        for m in _LINK_RE.finditer(body):
            if any(k in m.group(0).lower() for k in ("verify", "confirm", "sign-up", "signup", "validation", "activate")):
                link = m.group(0).rstrip(".,);]")
                break
    if not code and link:
        q = re.search(r"(?:code|token|verification_code)=([A-Za-z0-9_-]{4,})", link)
        if q:
            code = q.group(1)
    if not code and not link:
        m = _HEX_CODE_RE.search(body)
        if m:
            code = m.group(1)
    return code, link


def _flatten(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_flatten(v) for v in value)
    if isinstance(value, dict):
        if "text" in value and isinstance(value["text"], str):
            return value["text"]
        return "\n".join(_flatten(v) for v in value.values())
    return str(value)


# ---------------------------------------------------------------- providers
@dataclass
class Inbox:
    address: str
    provider: "Provider"
    handle: dict[str, Any] = field(default_factory=dict)
    domain: str = ""

    @property
    def username(self) -> str:
        return self.address.split("@", 1)[0]


class Provider:
    name = "provider"

    async def domains(self, session: aiohttp.ClientSession) -> list[str]:
        return []

    async def create(self, session: aiohttp.ClientSession, domain: str | None = None) -> Inbox:
        raise NotImplementedError

    async def messages(self, session: aiohttp.ClientSession, inbox: Inbox) -> list[str]:
        """Return flattened message bodies currently in the inbox."""
        raise NotImplementedError


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    base = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if extra:
        base.update(extra)
    return base


class FmailProvider(Provider):
    """fmail.men — free, keyless REST inboxes."""

    name = "fmail"
    base = "https://fmail.men/v1"

    async def domains(self, session: aiohttp.ClientSession) -> list[str]:
        try:
            async with session.get(f"{self.base}/domains", headers=_headers()) as r:
                if r.status >= 400:
                    return []
                body = await r.json(content_type=None)
        except Exception:
            return []
        out: list[str] = []
        if isinstance(body, dict):
            items = body.get("domains") or body.get("data") or []
            if isinstance(items, dict):
                items = items.get("domains", [])
            for item in items if isinstance(items, list) else []:
                if isinstance(item, str):
                    out.append(item)
                elif isinstance(item, dict) and item.get("domain"):
                    out.append(str(item["domain"]))
        return out

    async def create(self, session: aiohttp.ClientSession, domain: str | None = None) -> Inbox:
        url = f"{self.base}/random" + (f"?domain={domain}" if domain else "")
        async with session.get(url, headers=_headers()) as r:
            if r.status == 404 and domain:
                raise MailboxRefused(f"{self.name} refused domain {domain}")
            if r.status >= 400:
                raise MailboxRefused(f"{self.name} answered {r.status}")
            body = await r.json(content_type=None)
        if not isinstance(body, dict) or not body.get("address"):
            raise MailboxRefused(f"{self.name} returned no address")
        address = str(body["address"])
        return Inbox(address=address, provider=self, handle={"username": body.get("username") or address.split("@")[0], "domain": body.get("domain") or address.split("@")[-1]}, domain=address.split("@")[-1])

    async def messages(self, session: aiohttp.ClientSession, inbox: Inbox) -> list[str]:
        url = f"{self.base}/inbox/{inbox.handle.get('username', inbox.username)}"
        if inbox.handle.get("domain"):
            url += f"?domain={inbox.handle['domain']}"
        async with session.get(url, headers=_headers()) as r:
            if r.status >= 400:
                return []
            body = await r.json(content_type=None)
        emails = body.get("emails", []) if isinstance(body, dict) else []
        out: list[str] = []
        for mail in emails if isinstance(emails, list) else []:
            if isinstance(mail, dict):
                out.append(_flatten({k: mail.get(k) for k in ("subject", "body", "text", "html", "snippet", "from") if mail.get(k) is not None}))
            elif isinstance(mail, str):
                out.append(mail)
        return out


class MailTmProvider(Provider):
    """mail.tm (and mail.gw) inboxes created through the public REST API."""

    def __init__(self, name: str = "mailtm", base: str = "https://api.mail.tm") -> None:
        self.name = name
        self.base = base.rstrip("/")

    async def domains(self, session: aiohttp.ClientSession) -> list[str]:
        try:
            async with session.get(f"{self.base}/domains?page=1", headers=_headers()) as r:
                if r.status >= 400:
                    return []
                body = await r.json(content_type=None)
        except Exception:
            return []
        members = body.get("hydra:member", body.get("data", [])) if isinstance(body, dict) else body
        out: list[str] = []
        for item in members if isinstance(members, list) else []:
            if isinstance(item, dict) and item.get("domain") and item.get("isActive", True):
                out.append(str(item["domain"]))
            elif isinstance(item, dict) and item.get("domain") and item.get("isActive") is None:
                out.append(str(item["domain"]))
        return out

    async def create(self, session: aiohttp.ClientSession, domain: str | None = None) -> Inbox:
        domains = [domain] if domain else await self.domains(session)
        if not domains:
            raise MailboxRefused(f"{self.name} refused the request (no domain)")
        domain = domains[0] if not domain else domain
        local = "grt" + os.urandom(6).hex()
        address = f"{local}@{domain}"
        password = os.urandom(12).hex()
        async with session.post(f"{self.base}/accounts", json={"address": address, "password": password}, headers=_headers()) as r:
            if r.status >= 400:
                raise MailboxRefused(f"{self.name} refused account creation ({r.status})")
        async with session.post(f"{self.base}/token", json={"address": address, "password": password}, headers=_headers()) as r:
            if r.status >= 400:
                raise MailboxRefused(f"{self.name} refused the token request ({r.status})")
            auth = await r.json(content_type=None)
        token = str(auth.get("token") or "")
        if not token:
            raise MailboxRefused(f"{self.name} returned no token")
        return Inbox(address=address, provider=self, handle={"token": token, "password": password}, domain=domain)

    async def messages(self, session: aiohttp.ClientSession, inbox: Inbox) -> list[str]:
        headers = _headers({"Authorization": f"Bearer {inbox.handle.get('token', '')}"})
        async with session.get(f"{self.base}/messages?page=1", headers=headers) as r:
            if r.status >= 400:
                return []
            listing = await r.json(content_type=None)
        members = listing.get("hydra:member", []) if isinstance(listing, dict) else []
        out: list[str] = []
        for item in members if isinstance(members, list) else []:
            mid = item.get("id") if isinstance(item, dict) else None
            if not mid:
                continue
            async with session.get(f"{self.base}/messages/{mid}", headers=headers) as r:
                if r.status >= 400:
                    continue
                full = await r.json(content_type=None)
            if isinstance(full, dict):
                out.append(_flatten([full.get("subject"), full.get("text"), full.get("html"), full.get("intro")]))
        return out


class GuerrillaMailProvider(Provider):
    """guerrillamail.com ajax API."""

    name = "guerrilla"
    base = "https://api.guerrillamail.com/ajax.php"

    async def domains(self, session: aiohttp.ClientSession) -> list[str]:
        return ["guerrillamail.com", "sharklasers.com", "grr.la", "guerrillamailblock.com"]

    async def create(self, session: aiohttp.ClientSession, domain: str | None = None) -> Inbox:
        params = {"f": "get_email_address", "lang": "en", "site": domain or "guerrillamail.com"}
        async with session.get(self.base, params=params, headers=_headers()) as r:
            if r.status >= 400:
                raise MailboxRefused(f"{self.name} refused the request ({r.status})")
            body = await r.json(content_type=None)
        if not isinstance(body, dict) or not body.get("email_addr"):
            raise MailboxRefused(f"{self.name} returned no address")
        address = str(body["email_addr"])
        return Inbox(address=address, provider=self, handle={"sid_token": body.get("sid_token", ""), "email_id": body.get("email_id", 0)}, domain=address.split("@")[-1])

    async def messages(self, session: aiohttp.ClientSession, inbox: Inbox) -> list[str]:
        params = {"f": "check_email", "seq": 0, "sid_token": inbox.handle.get("sid_token", "")}
        async with session.get(self.base, params=params, headers=_headers()) as r:
            if r.status >= 400:
                return []
            listing = await r.json(content_type=None)
        items = listing.get("list", []) if isinstance(listing, dict) else []
        out: list[str] = []
        for item in items if isinstance(items, list) else []:
            mid = item.get("mail_id") if isinstance(item, dict) else None
            if not mid:
                continue
            params = {"f": "fetch_email", "email_id": mid, "sid_token": inbox.handle.get("sid_token", "")}
            async with session.get(self.base, params=params, headers=_headers()) as r:
                if r.status >= 400:
                    continue
                full = await r.json(content_type=None)
            if isinstance(full, dict):
                out.append(_flatten([full.get("mail_subject"), full.get("mail_body")]))
        return out


class TempApiProvider(Provider):
    """Generic ``/api/v1`` mailbox lane.

    Endpoint set recovered from the binary::

        GET  {base}/api/v1/domains
        POST {base}/api/v1/inboxes           {"domain": ...}
        GET  {base}/api/v1/mail/list?recipient=<address>
        GET  {base}/api/v1/mail/getHtml?region=...&id=...

    ``base`` comes from ``GRETONG_TEMPAPI_BASE``.
    """

    name = "tempapi"

    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    async def domains(self, session: aiohttp.ClientSession) -> list[str]:
        try:
            async with session.get(f"{self.base}/api/v1/domains", headers=_headers()) as r:
                if r.status >= 400:
                    return []
                body = await r.json(content_type=None)
        except Exception:
            return []
        items = body.get("domains", body.get("data", [])) if isinstance(body, dict) else body
        if isinstance(items, dict):
            items = items.get("domains", [])
        return [str(x if isinstance(x, str) else x.get("domain") or x.get("name")) for x in items or [] if x]

    async def create(self, session: aiohttp.ClientSession, domain: str | None = None) -> Inbox:
        payload = {"domain": domain} if domain else {}
        async with session.post(f"{self.base}/api/v1/inboxes", json=payload, headers=_headers()) as r:
            if r.status >= 400:
                raise MailboxRefused(f"{self.name} refused inbox creation ({r.status})")
            body = await r.json(content_type=None)
        data = body.get("data", body) if isinstance(body, dict) else {}
        address = data.get("address") or data.get("email") or data.get("inbox")
        if not address:
            raise MailboxRefused(f"{self.name} returned no address")
        address = str(address)
        return Inbox(address=address, provider=self, handle=dict(data), domain=address.split("@")[-1])

    async def messages(self, session: aiohttp.ClientSession, inbox: Inbox) -> list[str]:
        params = {"recipient": inbox.address}
        async with session.get(f"{self.base}/api/v1/mail/list", params=params, headers=_headers()) as r:
            if r.status >= 400:
                return []
            listing = await r.json(content_type=None)
        items = listing.get("data", listing.get("messages", listing)) if isinstance(listing, dict) else listing
        if isinstance(items, dict):
            items = items.get("messages", items.get("list", []))
        out: list[str] = []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, str):
                out.append(item)
                continue
            if not isinstance(item, dict):
                continue
            mid = item.get("id") or item.get("mail_id")
            region = item.get("region") or inbox.handle.get("region") or "default"
            if mid:
                try:
                    async with session.get(f"{self.base}/api/v1/mail/getHtml", params={"id": mid, "region": region}, headers=_headers()) as r:
                        if r.status < 400:
                            html = await r.text()
                            out.append(html)
                            continue
                except Exception:
                    pass
            out.append(_flatten([item.get("subject"), item.get("body"), item.get("html"), item.get("text")]))
        return out


# ------------------------------------------------------------------ service
PROVIDER_ORDER = ("fmail", "mailtm", "mailgw", "guerrilla")


class MailRouter:
    """Creates inboxes and waits for Cloudflare confirmation mail."""

    def __init__(self, store: MailStore, providers: list[Provider] | None = None, timeout_s: float = 30.0) -> None:
        self.store = store
        if providers is None:
            providers = [FmailProvider(), MailTmProvider("mailtm", "https://api.mail.tm"), MailTmProvider("mailgw", "https://api.mail.gw"), GuerrillaMailProvider()]
            extra = os.environ.get("GRETONG_MAIL_EXTRA", "").strip()
            if extra:
                for base in extra.split(","):
                    if base.strip():
                        providers.append(TempApiProvider(base.strip()))
            tempapi = os.environ.get("GRETONG_TEMPAPI_BASE", "").strip()
            if tempapi:
                providers.insert(0, TempApiProvider(tempapi))
        self.providers = providers
        self.timeout = aiohttp.ClientTimeout(total=timeout_s, connect=10)
        self._order = 0

    async def open(self) -> Inbox:
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            errors: list[str] = []
            ordered = self.providers[self._order % len(self.providers):] + self.providers[: self._order % len(self.providers)]
            for provider in ordered:
                try:
                    domains = [d for d in await provider.domains(session) if self.store.available(d)]
                    if domains:
                        self.store.remember_domains(domains)
                        for domain in domains[:3]:
                            try:
                                inbox = await provider.create(session, domain)
                                self._order += 1
                                return inbox
                            except MailboxRefused:
                                self.store.refuse(domain)
                                errors.append(f"{provider.name}:{domain}")
                        continue
                    inbox = await provider.create(session)
                    self._order += 1
                    return inbox
                except MailboxRefused as exc:
                    errors.append(f"{provider.name}: {exc}")
                    self.store.cool(provider.name)
                    continue
                except Exception as exc:
                    errors.append(f"{provider.name}: {exc.__class__.__name__}")
                    continue
        raise MailboxError("every mailbox lane refused the request (" + "; ".join(errors[-3:]) + ")")

    async def wait_for_verification(self, inbox: Inbox, timeout: float = 120.0, poll: float = 4.0) -> tuple[str, str]:
        """Poll ``inbox`` until a confirmation code or link shows up."""
        deadline = time.monotonic() + timeout
        seen: set[str] = set()
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            while time.monotonic() < deadline:
                try:
                    bodies = await inbox.provider.messages(session, inbox)
                except Exception:
                    bodies = []
                for body in bodies:
                    if not body or body in seen:
                        continue
                    seen.add(body)
                    code, link = extract_verification(body)
                    if code or link:
                        return code, link
                await asyncio.sleep(poll)
        raise MailboxNoMail("no confirmation mail arrived")
