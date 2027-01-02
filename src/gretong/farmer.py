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
import shutil
import string
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import browser as br
from .catalog import Catalog
from .config import Config, diag_log
from .egress import ROUTE_COOLDOWN_S, BurnStore, Egress, Route, route_summary
from .mailbox import MailboxError, MailboxNoMail, MailRouter, MailStore
from .paths import ensure_home, home_dir, store_dir
from .redact import mask_email
from .storelock import exclusive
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
API_EMAIL_VERIFY = "/api/v4/user/email-verification"
API_MEMBERSHIPS = "/api/v4/memberships"
API_USER_CREATE = "/api/v4/user/create"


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
        with exclusive(self.path):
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
        with exclusive(self.path):
            fd, tmp = tempfile.mkstemp(prefix=".slots-", suffix=".json", dir=str(self.dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(slots, fh, separators=(",", ":"))
                os.replace(tmp, self.path)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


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
        # Always use a throw-away profile: reusing a profile leaves the old
        # Cloudflare session cookies in place, so /sign-up redirects straight
        # to the previous account's home instead of showing the form.
        profile = home_dir() / "browser" / f"slot-{slot_index}-{os.urandom(4).hex()}"
        try:
            browser = br.Browser(profile, proxy=route.browser_proxy)
            try:
                await browser.launch()
            except br.BrowserError as exc:
                return self._diag_fail("Unknown", str(exc))
            page = await browser.new_page("about:blank")
            await page.navigate(br.SIGNUP_URL)
            ready_js = (
                "document.readyState === 'complete' && Boolean(document.querySelector("
                "'[data-testid=signup-input-email], input[type=email], input[name=signup_email]'))"
            )
            if not await page.wait_for(ready_js, timeout=SIGNUP_TIMEOUT):
                return self._diag_fail("Unknown", "sign-up form never appeared")
            await asyncio.sleep(1.0)
            if not await br.fill_signup_form(page, email, password):
                return self._diag_fail("Unknown", "sign-up form never appeared")
            await asyncio.sleep(0.5)
            # The sign-up page protects POST /api/v4/user/create with an
            # interactive Turnstile; synthetic JS clicks do not clear it.
            await br.solve_turnstile(page, attempts=4, timeout=10.0)
            started = time.time()
            await br.click_submit(page)

            # Either the signup endpoint answers, or the page moves straight
            # to the verification-code step.  Wait for whichever happens first.
            created = await self._wait_signup(page, started)
            if created is False:
                err = await self._inline_error(page) or await self._signup_error(page, started)
                if err:
                    self._burn_signup_route(route, err)
                return self._diag_fail("Unknown", "verification was refused")
            if created is None:
                # No API response captured; maybe the form showed an inline error.
                err = await self._inline_error(page) or await self._signup_error(page, started)
                if err:
                    self._burn_signup_route(route, err)
                    return self._diag_fail("Unknown", "verification was refused")
                if not await page.wait_for("document.querySelector('input[autocomplete=\"one-time-code\"], input[name=signup_verification_code], input[name*=code]')", timeout=15):
                    href = ""
                    try:
                        href = str(await page.evaluate("location.href") or "")
                    except Exception:
                        pass
                    if not (href and "/sign-up" not in href and "dash.cloudflare.com" in href):
                        return self._diag_fail("Unknown", "verification was refused")
            else:
                # Give the dashboard redirect a moment to settle.
                await page.wait_for(
                    "location.host.indexOf('dash.cloudflare.com') >= 0 && !location.pathname.match(/sign-up|login/)",
                    timeout=30,
                )

            # Confirmation mail
            try:
                code, link = await mail.wait_for_verification(inbox, timeout=MAIL_TIMEOUT)
            except MailboxNoMail:
                MailStore(slot_index).quarantine(inbox.domain or inbox.provider.name)
                return self._diag_fail("Unknown", "no confirmation mail arrived")

            verified = await self._verify_email(page, code, link, email, password, mail, inbox)
            if not verified:
                _evt("evt-farm-verify-failed", email=mask_email(email))
                return self._diag_fail("Unknown", "email verification did not complete")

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
            try:
                shutil.rmtree(profile, ignore_errors=True)
            except Exception:
                pass

    async def _wait_signup(self, page: br.Page, started: float, timeout: float = 30.0) -> bool | None:
        """Return True if signup succeeded, False if refused, None if no answer.

        Only the ``POST /api/v4/user/create`` response (or the dashboard
        redirect it triggers) decides success/failure.  Earlier versions
        treated any 403/429 from ``GET /api/v4/user`` as a refused signup,
        which misclassified a normal unauthenticated probe.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for resp in list(page.responses):
                if resp.at < started - 0.05:
                    continue
                if API_USER_CREATE not in resp.url:
                    continue
                if 200 <= resp.status < 400:
                    return True
                if resp.status >= 400:
                    return False
            try:
                for item in await br.read_hook_responses(page, API_USER_CREATE):
                    if float(item.get("at", 0)) / 1000.0 >= started - 1.0:
                        status = int(item.get("status") or 0)
                        if 200 <= status < 400:
                            return True
                        if status >= 400:
                            return False
            except Exception:
                pass
            try:
                href = str(await page.evaluate("location.href") or "")
            except Exception:
                href = ""
            if href:
                parts = urlsplit(href)
                if parts.hostname == "dash.cloudflare.com":
                    path = parts.path.rstrip("/")
                    if path in ("", "/home") or path.endswith("/home") or "two-factor-interstitial" in href:
                        return True
                    if path.endswith("/email-verification"):
                        # Some alternate flows jump straight to the verify view.
                        return True
            try:
                if bool(
                    await page.evaluate(
                        "Boolean(document.querySelector('input[autocomplete=\"one-time-code\"], input[name=signup_verification_code], input[name*=code]'))"
                    )
                ):
                    return None
            except Exception:
                pass
            await asyncio.sleep(0.5)
        return None

    async def _signup_error(self, page: br.Page, started: float) -> str:
        """Extract the API error text from the captured signup response."""
        for resp in list(page.responses):
            if resp.at < started - 0.05 or API_USER_CREATE not in resp.url or resp.status < 400:
                continue
            try:
                data = json.loads(resp.body)
            except Exception:
                continue
            errs = data.get("errors") if isinstance(data, dict) else None
            if isinstance(errs, list) and errs and isinstance(errs[0], dict):
                first = errs[0]
                return f"{resp.status} code {first.get('code', '')} {first.get('message', '')}".strip()
        return ""

    def _burn_signup_route(self, route: Route, reason: str) -> None:
        """Cool a route that Cloudflare refused; burn its network if proxied."""
        seconds = ROUTE_COOLDOWN_S
        if route.is_direct:
            # Direct is the fallback when every proxy is dead.  Cooling it
            # longer than the farmer's own retry wait makes the next cycle
            # abort immediately with "no exit route answered a probe".
            seconds = min(ROUTE_COOLDOWN_S, max(0.0, LIMIT_WAIT_S))
        self.egress.burn_store.burn_route(
            route,
            f"signup refused: {reason}",
            seconds=seconds,
            burn_network=not route.is_direct,
        )
        _evt("evt-farm-burn", route=route.label)

    async def _inline_error(self, page: br.Page) -> str:
        try:
            text = await page.evaluate("(document.querySelector('[role=alert], .error, [data-testid*=error]') || {}).innerText || ''")
            return str(text or "").strip()[:200]
        except Exception:
            return ""

    # --------------------------------------------------------- email verify
    async def _email_verified(self, page: br.Page, timeout: float = 0.0) -> bool:
        """Check ``GET /api/v4/user`` (``email_verified``) until timeout."""
        script = r"""
        (async () => {
          try {
            const r = await fetch('/api/v4/user', { credentials: 'include' });
            const b = await r.json();
            const u = (b && b.result) || {};
            return JSON.stringify({ ok: r.ok, status: r.status, verified: Boolean(u.email_verified) });
          } catch (e) {
            return JSON.stringify({ ok: false, status: 0, verified: false, error: String(e) });
          }
        })()
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                raw = await page.evaluate(script, timeout=20)
                info = json.loads(raw) if isinstance(raw, str) else {}
                if info.get("verified"):
                    return True
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(1.5)

    async def _wait_email_verification_response(self, page: br.Page, started: float, timeout: float = 25.0) -> int:
        """Wait for the frontend's PUT /api/v4/user/email-verification."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for resp in list(page.responses):
                if resp.at >= started - 0.05 and API_EMAIL_VERIFY in resp.url and resp.status:
                    return int(resp.status)
            try:
                for item in await br.read_hook_responses(page, API_EMAIL_VERIFY):
                    if float(item.get("at", 0)) / 1000.0 >= started - 1.0:
                        status = int(item.get("status") or 0)
                        if status:
                            return status
            except Exception:
                pass
            await asyncio.sleep(0.5)
        return 0

    async def _put_email_verification(self, page: br.Page, token: str) -> int:
        """Call PUT /api/v4/user/email-verification from the dashboard origin."""
        script = r"""
        (async (token) => {
          const findKey = (obj, keys, depth) => {
            if (!obj || typeof obj !== 'object' || depth > 6) return '';
            for (const k of keys) {
              if (typeof obj[k] === 'string' && obj[k]) return obj[k];
            }
            for (const v of Object.values(obj)) {
              const found = findKey(v, keys, depth + 1);
              if (found) return found;
            }
            return '';
          };
          let atok = '';
          try {
            const boot = await fetch('/api/v4/system/bootstrap', { credentials: 'include' }).then(r => r.json());
            atok = findKey(boot, ['atok', 'x-atok', 'security_token'], 0);
          } catch (e) {}
          if (!atok) {
            try { atok = localStorage.getItem('atok') || sessionStorage.getItem('atok') || ''; } catch (e) {}
          }
          const put = async (extra) => fetch('/api/v4/user/email-verification', {
            method: 'PUT',
            credentials: 'include',
            headers: Object.assign({ 'content-type': 'application/json' }, extra || {}),
            body: JSON.stringify({ token }),
          });
          let r = await put({});
          if (!r.ok && r.status === 403) {
            // Retry with the dashboard CSRF headers when the plain call is
            // rejected; an empty x-atok header must not be sent.
            const extra = { 'x-cross-site-security': 'dash' };
            if (atok) extra['x-atok'] = atok;
            r = await put(extra);
            if (!r.ok && atok) r = await put({});
          }
          let body = null;
          try { body = await r.json(); } catch (e) {}
          return JSON.stringify({ status: r.status, ok: r.ok, hasAtok: Boolean(atok), body });
        })(%s)
        """ % json.dumps(token)
        try:
            raw = await page.evaluate(script, timeout=45)
            info = json.loads(raw) if isinstance(raw, str) else {}
            status = int(info.get("status") or 0)
            if status:
                _evt("evt-farm-verify-put", status=status, atok=int(bool(info.get("hasAtok"))))
            return status
        except Exception:
            return 0

    async def _resend_email_verification(self, page: br.Page) -> bool:
        """Ask Cloudflare for a fresh verification mail."""
        script = r"""
        (async () => {
          try {
            const r = await fetch('/api/v4/user/email-verification', {
              method: 'DELETE',
              credentials: 'include',
              headers: { 'content-type': 'application/json' },
            });
            let b = null; try { b = await r.json(); } catch (e) {}
            return JSON.stringify({ status: r.status, ok: r.ok, body: b });
          } catch (e) {
            return JSON.stringify({ status: 0, ok: false });
          }
        })()
        """
        try:
            raw = await page.evaluate(script, timeout=30)
            info = json.loads(raw) if isinstance(raw, str) else {}
            if info.get("ok"):
                _evt("evt-farm-verify-resend", status=int(info.get("status") or 200))
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _token_from_link(link: str) -> str:
        if not link:
            return ""
        try:
            query = parse_qs(urlsplit(link).query)
        except Exception:
            return ""
        for key in ("token", "code", "verification_code"):
            values = query.get(key) or []
            if values and values[0]:
                return str(values[0])
        return ""

    async def _verify_email(
        self,
        page: br.Page,
        code: str,
        link: str,
        email: str,
        password: str,
        mail: MailRouter,
        inbox: Any,
    ) -> bool:
        """Redeem the confirmation mail and wait until email_verified=true.

        The link page itself issues ``PUT /api/v4/user/email-verification``;
        we capture that response, then fall back to a direct PUT from the page
        context and one resend cycle with the fresh token.  A newly verified
        account can take a few seconds to propagate, hence the polling.
        """
        if code and not link:
            await br.fill_verification_code(page, code)
        if link:
            started = time.time()
            await page.navigate(link)
            # If the link lands on the login page, sign in again first.
            await asyncio.sleep(2.0)
            try:
                href = str(await page.evaluate("location.href") or "")
            except Exception:
                href = ""
            if "/login" in href:
                await br.login(page, email, password)
                started = time.time()
                await page.navigate(link)
            await self._wait_email_verification_response(page, started, timeout=25.0)
            if await self._email_verified(page, timeout=12.0):
                return True
            token = self._token_from_link(link)
            if token:
                await self._put_email_verification(page, token)
                if await self._email_verified(page, timeout=15.0):
                    return True
        elif code:
            if await self._email_verified(page, timeout=10.0):
                return True
        # One resend cycle with a fresh token/email.
        if await self._resend_email_verification(page):
            try:
                code2, link2 = await mail.wait_for_verification(
                    inbox,
                    timeout=min(MAIL_TIMEOUT, 90.0),
                    ignore_links={link} if link else None,
                )
            except MailboxNoMail:
                return False
            if link2:
                started = time.time()
                await page.navigate(link2)
                await self._wait_email_verification_response(page, started, timeout=20.0)
                if await self._email_verified(page, timeout=12.0):
                    return True
                token2 = self._token_from_link(link2)
                if token2:
                    await self._put_email_verification(page, token2)
                    if await self._email_verified(page, timeout=15.0):
                        return True
            elif code2:
                await br.fill_verification_code(page, code2)
                if await self._email_verified(page, timeout=12.0):
                    return True
        return await self._email_verified(page, timeout=3.0)

    async def _create_token(self, page: br.Page) -> tuple[str, str, str] | None:
        """Create a Workers AI API token from the logged-in dashboard page."""
        script = r"""
        (async () => {
          const findKey = (obj, keys, depth) => {
            if (!obj || typeof obj !== 'object' || depth > 6) return '';
            for (const k of keys) {
              if (typeof obj[k] === 'string' && obj[k]) return obj[k];
            }
            for (const v of Object.values(obj)) {
              const found = findKey(v, keys, depth + 1);
              if (found) return found;
            }
            return '';
          };
          const headers = { 'content-type': 'application/json' };
          try {
            const boot = await fetch('/api/v4/system/bootstrap', { credentials: 'include' }).then(r => r.json());
            const atok = findKey(boot, ['atok', 'x-atok'], 0);
            if (atok) headers['x-atok'] = atok;
          } catch (e) {}
          if (!headers['x-atok']) {
            try {
              for (const key of ['atok', 'x-atok', 'X-Atok']) {
                const v = localStorage.getItem(key) || sessionStorage.getItem(key);
                if (v) headers['x-atok'] = v;
              }
            } catch (e) {}
          }
          try { headers['x-atok'] = headers['x-atok'] || (document.cookie.match(/(?:^|; )atok=([^;]+)/) || [])[1] || ''; } catch (e) {}
          if (!headers['x-atok']) delete headers['x-atok'];
          const j = async (url, init) => {
            const r = await fetch(url, Object.assign({ credentials: 'include', headers }, init || {}));
            let b = null; try { b = await r.json(); } catch (e) {}
            return { ok: r.ok, status: r.status, body: b };
          };
          const user = await j('/api/v4/user');
          const accounts = await j('/api/v4/accounts');
          const u = (user.body && user.body.result) || {};
          let accs = ((accounts.body && accounts.body.result) || []);
          if (!Array.isArray(accs)) accs = [];
          if (!accs.length) {
            const memberships = await j('/api/v4/memberships');
            const rows = (memberships.body && memberships.body.result) || [];
            if (Array.isArray(rows)) accs = rows.map(x => (x && x.account) || x).filter(Boolean);
          }
          const acct = accs[0] || {};
          const accountId = accs.length === 1 ? accs[0].id : (acct.id || u.account_id || (u.accounts && u.accounts[0] && u.accounts[0].id) || '');
          if (!accountId) {
            return JSON.stringify({ accountId: '', email: u.email || '', emailVerified: Boolean(u.email_verified), token: '', tokenStatus: 0 });
          }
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
          if (!tok.ok && tok.status !== 400) {
            tok = await j('/api/v4/user/tokens', { method: 'POST', body: JSON.stringify({ name, policies: [policy], condition: {} }) });
          }
          const result = (tok.body && tok.body.result) || tok.body || {};
          const errs = (tok.body && tok.body.errors) || [];
          return JSON.stringify({
            accountId,
            email: u.email || '',
            emailVerified: Boolean(u.email_verified),
            token: result.value || result.token || '',
            tokenStatus: tok.status,
            tokenError: (errs[0] && errs[0].message) || '',
          });
        })()
        """
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if await page.wait_for("location.host.indexOf('dash.cloudflare.com') >= 0 && !location.pathname.match(/sign-up|verify|login/)", timeout=10):
                break
            await asyncio.sleep(1)
        info: dict[str, Any] = {}
        for attempt in range(3):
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
            # 400 code 1211 = verification just happened and has not propagated.
            status = int(info.get("tokenStatus") or 0)
            err = str(info.get("tokenError") or "").lower()
            if status == 400 and ("verify your email" in err or "verification" in err) and not info.get("emailVerified"):
                # Without email_verified=true retrying cannot help.
                break
            if status in (400, 401, 403, 429) and attempt < 2:
                await asyncio.sleep(4.0)
                continue
            break
        # Fall back to the page hooks in case the direct fetch was blocked.
        for item in await br.read_hook_responses(page, "/api/v4/user/tokens"):
            data = item.get("json") or {}
            result = data.get("result") or {} if isinstance(data, dict) else {}
            value = result.get("value") if isinstance(result, dict) else ""
            if value:
                acct = await self._find_account_id(page)
                if acct:
                    return str(value), acct, str(info.get("email") or "")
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
    async def _wait_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def run_forever(self) -> None:
        backoff = 5.0
        idle_logged = False
        while not self._stopped.is_set():
            try:
                self.config = Config.load()
                if not self.config.farming_enabled:
                    if not idle_logged:
                        _evt("evt-farm-idle", reason="farming_disabled")
                        idle_logged = True
                    await self._wait_stop(15)
                    continue
                idle_logged = False
                if self.healthy_count() >= self.target:
                    await self._wait_stop(30)
                    continue
                result = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A malformed config or unreadable vault must not kill the
                # background farmer; log it and retry with backoff.
                self._diag_fail("Unknown", f"{exc.__class__.__name__}: {exc}")
                backoff = min(backoff * 2, 300.0)
                await self._wait_stop(backoff)
                continue
            if result.ok:
                backoff = 5.0
                await self._wait_stop(2)
                continue
            reason = result.reason.lower()
            wait_s = backoff
            if "limit" in reason or "refused" in reason or "mail" in reason or "probe" in reason:
                wait_s = LIMIT_WAIT_S
            _evt("evt-farm-limit", wait_s=int(wait_s)) if "limit" in reason else None
            backoff = min(backoff * 2, 300.0)
            await self._wait_stop(wait_s)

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
            ids = await upstream.refresh_models(account)
            if ids:
                return ids
        ids = await upstream.refresh_models(None)
        if ids:
            return ids
    except Exception:
        pass
    try:
        offers = catalog.seed()
        return list(offers.keys())
    except Exception:
        return []
