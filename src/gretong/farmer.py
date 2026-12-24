"""Account farmer: browser sign-up + disposable mailbox + exit routes.

One successful run yields an account record in ``store/pool.enc``:

    email, password, account_id, api_token (cfut_...) , state=healthy

The flow mirrors the closed-source supervisor:

    probe exit route -> open mailbox -> drive dashboard sign-up in a real
    browser -> wait for the confirmation mail -> submit the code -> create an
    API token with the Workers AI permission groups -> confirm the token
    answers "say ok" on a free model -> store it.

Every step emits ``event=<evt-farm-...>`` diagnostics into
``logs/diag-YYYY-MM-DD.log``; failures never crash the HTTP gateway.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import string
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import browser as br
from .catalog import Catalog
from .config import Config, diag_log
from .egress import BurnStore, Egress, Route, route_summary
from .mailbox import MailboxError, MailboxNoMail, MailRouter, MailStore
from .paths import ensure_home, home_dir, store_dir
from .redact import mask_email
from .upstream import probe_account
from .vault import Account, Pool

TARGET_HEALTHY = int(os.environ.get("GRETONG_FARM_TARGET", "4") or 4)
LIMIT_WAIT_S = float(os.environ.get("GRETONG_FARM_LIMIT_WAIT", "120") or 120)
SIGNUP_TIMEOUT = float(os.environ.get("GRETONG_SIGNUP_TIMEOUT", "90") or 90)
MAIL_TIMEOUT = float(os.environ.get("GRETONG_MAIL_TIMEOUT", "120") or 120)

# Public API endpoints driven from the page context (dashboard origin).
API_USER = "/api/v4/user"
API_ACCOUNTS = "/api/v4/accounts"
API_TOKENS = "/api/v4/user/tokens"
API_BOOTSTRAP = "/api/v4/system/bootstrap"


def _evt(event: str, **fields: Any) -> None:
    text = event + "".join(f" {k}={v}" for k, v in fields.items() if v is not None and v != "")
    diag_log(text)
    try:
        from .paths import logs_dir

        with open(logs_dir() / "serve.out", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


class SlotStore:
    """store/slots.json — four stable hex slot ids."""

    def __init__(self, directory: Path | None = None) -> None:
        ensure_home()
        self.dir = directory or store_dir()
        self.path = self.dir / "slots.json"

    def load(self) -> list[str]:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, list) and raw:
                    return [str(x) for x in raw]
                if isinstance(raw, dict) and isinstance(raw.get("slots"), list) and raw["slots"]:
                    return [str(x) for x in raw["slots"]]
            except Exception:
                pass
        slots = [os.urandom(8).hex() for _ in range(4)]
        self.save(slots)
        return slots

    def save(self, slots: list[str]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(slots, separators=(",", ":")), encoding="utf-8")


def _random_password(length: int = 18) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#%^*-_"
    return "".join(random.SystemRandom().choice(alphabet) for _ in range(length))


@dataclass
class FarmAttempt:
    ok: bool
    reason: str = ""
    account: Account | None = None


class Farmer:
    def __init__(
        self,
        pool: Pool | None = None,
        catalog: Catalog | None = None,
        config: Config | None = None,
        egress: Egress | None = None,
    ) -> None:
        self.pool = pool or Pool()
        self.catalog = catalog or Catalog()
        self.config = config or Config.load()
        self.egress = egress or Egress()
        self.slots = SlotStore()
        self._slot_cursor = 0
        self._stopped = asyncio.Event()
        self.target = TARGET_HEALTHY
        self._run_lock = asyncio.Lock()

    # ------------------------------------------------------------- helpers
    def _next_slot(self) -> tuple[int, str]:
        slots = self.slots.load()
        index = self._slot_cursor % len(slots)
        self._slot_cursor += 1
        return index, slots[index]

    def healthy_count(self) -> int:
        return self.pool.stats().get("healthy", 0)

    def stop(self) -> None:
        self._stopped.set()

    def _diag_fail(self, klass: str, reason: str) -> FarmAttempt:
        _evt("evt-farm-failed", **{"class": klass, "reason": json.dumps(reason)[1:-1]})
        return FarmAttempt(ok=False, reason=reason)

    # -------------------------------------------------------------- run_once
    async def run_once(self) -> FarmAttempt:
        """Try to farm a single account end to end."""
        if self._run_lock.locked():
            return FarmAttempt(ok=False, reason="another farm run is in progress")
        async with self._run_lock:
            return await self._run_locked()

    async def _run_locked(self) -> FarmAttempt:
        slot_index, slot = self._next_slot()
        route = await self.egress.ensure_route()
        if route is None:
            return self._diag_fail("Network", "no exit route answered a probe")
        if not route.is_direct and route.ip:
            _evt("evt-farm-hop", route=route.label, ip=route.ip)

        mail = MailRouter(MailStore(slot_index))
        try:
            inbox = await mail.open()
        except MailboxError:
            return self._diag_fail("Unknown", "every mailbox lane refused the request")
        _evt("evt-farm-mail-hop", provider=inbox.provider.name, domain=inbox.domain)

        browser: br.Browser | None = None
        email = inbox.address
        password = _random_password()
        try:
            profile = home_dir() / "browser" / f"slot-{slot_index}"
            browser = br.Browser(profile, proxy=route.url or None)
            try:
                await browser.launch()
            except br.BrowserError as exc:
                return self._diag_fail("Unknown", str(exc))
            page = await browser.new_page("about:blank")
            await page.navigate(br.SIGNUP_URL)
            if not await page.wait_for("document.readyState === 'complete' && (document.querySelector('input[type=email], input[name=signup_email]'))", timeout=SIGNUP_TIMEOUT):
                return self._diag_fail("Unknown", "sign-up form never appeared")
            if not await br.fill_signup_form(page, email, password):
                return self._diag_fail("Unknown", "sign-up form never appeared")
            started = time.time()
            await br.click_submit(page)

            # Either the signup endpoint answers, or the page moves straight
            # to the verification-code step.  Wait for whichever happens first.
            created = await self._wait_signup(page, started)
            if created is False:
                return self._diag_fail("Unknown", "verification was refused")
            if created is None:
                # No API response captured; maybe the form showed an inline error.
                err = await self._inline_error(page)
                if err:
                    self.egress.burn_store.burn_route(route, f"signup refused: {err}")
                    _evt("evt-farm-burn", route=route.label)
                    return self._diag_fail("Unknown", "verification was refused")
                if not await page.wait_for("document.querySelector('input[autocomplete=\"one-time-code\"], input[name=signup_verification_code], input[name*=code]')", timeout=15):
                    return self._diag_fail("Unknown", "verification was refused")

            # Confirmation mail
            try:
                code, link = await mail.wait_for_verification(inbox, timeout=MAIL_TIMEOUT)
            except MailboxNoMail:
                MailStore(slot_index).quarantine(inbox.domain or inbox.provider.name)
                return self._diag_fail("Unknown", "no confirmation mail arrived")

            if code:
                await br.fill_verification_code(page, code)
            elif link:
                await page.navigate(link)
            if not await page.wait_for("location.host.indexOf('dash.cloudflare.com') >= 0 && !location.pathname.match(/sign-up|verify/)", timeout=45):
                # Some flows stay on the same path while swapping the view.
                await asyncio.sleep(2)

            token_info = await self._create_token(page)
            if token_info is None:
                return self._diag_fail("Unknown", "the dashboard never handed over its request token")
            api_token, account_id, user_email = token_info
            if not api_token or not account_id:
                return self._diag_fail("Unknown", "the new token never answered the free endpoint")

            account = Account(
                id=os.urandom(8).hex(),
                email=user_email or email,
                password=password,
                api_token=api_token,
                account_id=account_id,
                source="farm",
            )
            ok, detail = await probe_account(account)
            if not ok:
                _evt("evt-farm-failed", **{"class": "Unknown", "reason": "the new token never answered the free endpoint"})
                return FarmAttempt(ok=False, reason=f"token probe failed: {detail}")
            self.pool.add(account)
            _evt("evt-farm-ok", slot=slot_index, account=account_id, email=mask_email(account.email))
            return FarmAttempt(ok=True, account=account)
        except br.BrowserError as exc:
            return self._diag_fail("Unknown", str(exc))
        except Exception as exc:  # keep the supervisor alive on unexpected errors
            return self._diag_fail("Unknown", f"{exc.__class__.__name__}: {exc}")
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

    async def _wait_signup(self, page: br.Page, started: float) -> bool | None:
        """Return True if signup succeeded, False if refused, None if no answer."""
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            for resp in list(page.responses):
                if resp.at < started:
                    continue
                url = resp.url
                if any(part in url for part in ("/api/v4/user/create", "/api/v4/user", "/signup", "/api/v4/login", "/api/v4/system/bootstrap")):
                    if resp.status in (403, 429):
                        return False
                    if resp.status >= 400:
                        continue
            # Turnstile token present and form submitted -> wait a bit more.
            for item in await br.read_hook_responses(page, "/api/v4/user"):
                if item.get("at", 0) / 1000.0 >= started - 1:
                    status = int(item.get("status") or 0)
                    if status in (403, 429):
                        return False
                    if 200 <= status < 300:
                        return True
            await asyncio.sleep(0.5)
        if await page.wait_for("document.querySelector('input[autocomplete=\"one-time-code\"], input[name=signup_verification_code], input[name*=code]')", timeout=3):
            return None
        if await page.wait_for("document.querySelector('[role=alert], .error, [data-testid*=error]')", timeout=3):
            return False
        return None

    async def _inline_error(self, page: br.Page) -> str:
        try:
            text = await page.evaluate("(document.querySelector('[role=alert], .error, [data-testid*=error]') || {}).innerText || ''")
            return str(text or "").strip()[:200]
        except Exception:
            return ""

    async def _create_token(self, page: br.Page) -> tuple[str, str, str] | None:
        """Create a Workers AI API token from the logged-in dashboard page."""
        script = r"""
        (async () => {
          const headers = { 'content-type': 'application/json' };
          try {
            for (const key of ['atok', 'x-atok', 'X-Atok']) {
              const v = localStorage.getItem(key) || sessionStorage.getItem(key);
              if (v) headers['x-atok'] = v;
            }
          } catch (e) {}
          try { headers['x-atok'] = headers['x-atok'] || (document.cookie.match(/(?:^|; )atok=([^;]+)/) || [])[1] || ''; } catch (e) {}
          const j = async (url, init) => {
            const r = await fetch(url, Object.assign({ credentials: 'include', headers }, init || {}));
            let b = null; try { b = await r.json(); } catch (e) {}
            return { ok: r.ok, status: r.status, body: b };
          };
          const user = await j('/api/v4/user');
          const accounts = await j('/api/v4/accounts');
          const u = (user.body && user.body.result) || {};
          const accs = ((accounts.body && accounts.body.result) || []);
          const acct = accs[0] || {};
          const accountId = accs.length === 1 ? accs[0].id : (acct.id || u.account_id || (u.accounts && u.accounts[0] && u.accounts[0].id) || '');
          const policy = {
            effect: 'allow',
            resources: { ['com.cloudflare.api.account.' + accountId]: '*' },
            permission_groups: [
              { id: 'a92d2450e05d4e7bb7d0a64968f83d11' },
              { id: 'bacc64e0f6c34fc0883a1223f938a104' }
            ]
          };
          const name = 'gretong-' + Math.random().toString(16).slice(2, 10);
          let tok = await j('/api/v4/user/tokens', { method: 'POST', body: JSON.stringify({ name, policies: [policy] }) });
          if (!tok.ok) {
            tok = await j('/api/v4/user/tokens', { method: 'POST', body: JSON.stringify({ name, policies: [policy], condition: {} }) });
          }
          const result = (tok.body && tok.body.result) || tok.body || {};
          return JSON.stringify({ accountId, email: u.email || '', token: result.value || result.token || '', tokenStatus: tok.status });
        })()
        """
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if await page.wait_for("location.host.indexOf('dash.cloudflare.com') >= 0 && !location.pathname.match(/sign-up|verify|login/)", timeout=10):
                break
            await asyncio.sleep(1)
        try:
            raw = await page.evaluate(script, timeout=60)
            info = json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            info = {}
        token = str(info.get("token") or "")
        account_id = str(info.get("accountId") or "")
        email = str(info.get("email") or "")
        if token and account_id:
            return token, account_id, email
        # Fall back to the page hooks in case the direct fetch was blocked.
        for item in await br.read_hook_responses(page, "/api/v4/user/tokens"):
            data = item.get("json") or {}
            result = data.get("result") or {} if isinstance(data, dict) else {}
            value = result.get("value") if isinstance(result, dict) else ""
            if value:
                acct = await self._find_account_id(page)
                if acct:
                    return str(value), acct, email
        return None

    async def _find_account_id(self, page: br.Page) -> str:
        for item in await br.read_hook_responses(page, "/api/v4/accounts"):
            data = item.get("json") or {}
            result = data.get("result") if isinstance(data, dict) else None
            if isinstance(result, list) and result and isinstance(result[0], dict) and result[0].get("id"):
                return str(result[0]["id"])
        try:
            raw = await page.evaluate("(async () => { const r = await fetch('/api/v4/accounts', {credentials:'include'}); const b = await r.json(); return JSON.stringify((b.result || [])[0] || {}); })()")
            return str((json.loads(raw or "{}") or {}).get("id") or "")
        except Exception:
            return ""

    # ------------------------------------------------------------ supervisor
    async def run_forever(self) -> None:
        backoff = 5.0
        while not self._stopped.is_set():
            self.config = Config.load()
            if not self.config.farming_enabled:
                _evt("evt-farm-idle", reason="farming_disabled")
                try:
                    await asyncio.wait_for(self._stopped.wait(), timeout=15)
                except asyncio.TimeoutError:
                    pass
                continue
            if self.healthy_count() >= self.target:
                try:
                    await asyncio.wait_for(self._stopped.wait(), timeout=30)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                result = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = self._diag_fail("Unknown", f"{exc.__class__.__name__}: {exc}")
            if result.ok:
                backoff = 5.0
                await asyncio.sleep(2)
                continue
            reason = result.reason.lower()
            wait_s = backoff
            if "limit" in reason or "refused" in reason or "mail" in reason or "probe" in reason:
                wait_s = LIMIT_WAIT_S
            _evt("evt-farm-limit", wait_s=int(wait_s)) if "limit" in reason else None
            backoff = min(backoff * 2, 300.0)
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass

    def summary(self) -> dict[str, Any]:
        stats = self.pool.stats()
        routes = self.egress.load_routes()
        return {
            **stats,
            "routes": len(routes),
            "routes_detail": route_summary(routes),
            "target": self.target,
        }


async def refresh_catalog(pool: Pool | None = None, catalog: Catalog | None = None) -> list[str]:
    """Refresh the upstream model catalog using the first healthy account."""
    from .upstream import Upstream

    pool = pool or Pool()
    catalog = catalog or Catalog()
    upstream = Upstream(pool, catalog)
    try:
        accounts = pool.accounts()
        account = next((a for a in accounts if a.available()), None)
        if account is not None:
            return await upstream.refresh_models(account)
        return await upstream.refresh_models(None)
    except Exception:
        return []
