"""Upstream inference client.

Gretong fronts Workers AI (Cloudflare's OpenAI-compatible inference API) with
an encrypted pool of farmed accounts.  Every account carries an API token and
the account id it belongs to.  Requests are sent to:

    {base}/accounts/{account_id}/ai/v1/chat/completions

where ``base`` defaults to ``https://api.cloudflare.com/client/v4``.  When an
account id is missing the public inference path
``{base}/public/inference/openai/v1/chat/completions`` is used instead.

``GRETONG_UPSTREAM_BASE`` overrides ``base``.  If the override already ends in
``/chat/completions`` it is used verbatim.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator, Iterable

import aiohttp

from . import __version__
from .catalog import Catalog, Offer, parse_model_ids
from .vault import Account, Pool

DEFAULT_BASE = "https://api.cloudflare.com/client/v4"
CHAT_PATH = "/accounts/{account_id}/ai/v1/chat/completions"
PUBLIC_CHAT_PATH = "/public/inference/openai/v1/chat/completions"
MODELS_PATHS = (
    "/accounts/{account_id}/ai/v1/models",
    "/public/inference/openai/v1/models",
)
USER_AGENT = f"gretong/{__version__}"

_SYSTEM_PROMPT = (
    "You are a helpful assistant. Answer accurately and concisely. "
    "If a request is ambiguous, state your assumption and continue."
)

# Workers AI free accounts get 10,000 neurons per UTC day; Cloudflare reports
# exhaustion as code 4006 or a "daily free allocation" message.  Parking until
# the next 00:00 UTC avoids probing every account once a minute for hours.
DAILY_QUOTA_CODES = {4006}
DAILY_QUOTA_PHRASES = (
    "daily free allocation",
    "daily free neuron",
    "daily neuron",
    "10,000 neurons",
    "10000 neurons",
    "used up your daily",
)
# Only clear credential/account failures should permanently burn an account.
# Other 401/403 responses (WAF/challenge pages, transient edge blocks) are
# parked for a while so an account is never lost to a temporary refusal.
AUTH_BURN_CODES = {9109, 10000}
# Explicit credential/account errors only.  Generic 403 text such as
# "authentication required" or "unauthorized" is too often an edge/WAF policy
# refusal and is parked instead of permanently burning the account.
AUTH_BURN_PHRASES = (
    "invalid api token",
    "invalid api key",
    "invalid token",
    "token revoked",
    "token expired",
    "deactivated",
    "account is disabled",
    "account has been disabled",
    "account not found",
)
AUTH_PARK_S = 900.0
# Network errors, malformed 2xx bodies and unexpected 5xx answers cool the
# account briefly so one broken account is not retried on every request.
TRANSIENT_PARK_S = 30.0
# Cap on the first streaming bytes inspected before committing to a route.
STREAM_PREFETCH_MAX = 256 * 1024


def _env_base() -> str:
    return (os.environ.get("GRETONG_UPSTREAM_BASE") or DEFAULT_BASE).rstrip("/")


def _url_for(base: str, account_id: str, template: str) -> str:
    if base.endswith("/chat/completions"):
        return base
    path = template.format(account_id=account_id or "")
    return base + path


@dataclass
class UpstreamFailure:
    status: int
    message: str
    retryable: bool = True
    park_seconds: float | None = None
    burn: bool = False
    account_id: str = ""


class UpstreamError(RuntimeError):
    def __init__(self, failure: UpstreamFailure) -> None:
        super().__init__(failure.message)
        self.failure = failure


@dataclass
class Completion:
    """Result of a chat completion: either decoded JSON or an SSE iterator."""

    stream: bool
    data: dict[str, Any] | None = None
    chunks: AsyncIterator[bytes] | None = None
    account: Account | None = None
    model: str = ""


@dataclass
class _Attempt:
    accounts_tried: int = 0
    last_error: str = ""
    status: int = 0


class Upstream:
    def __init__(
        self,
        pool: Pool,
        catalog: Catalog | None = None,
        base_url: str | None = None,
        timeout_s: float = 120.0,
        max_accounts: int = 3,
    ) -> None:
        self.pool = pool
        self.catalog = catalog or Catalog()
        self.base_url = (base_url or _env_base()).rstrip("/")
        self.timeout_s = float(timeout_s)
        # Streaming responses may legitimately run longer than timeout_s; the
        # sock_read timeout still bounds every individual read.
        self.timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=self.timeout_s)
        self.max_accounts = max(1, max_accounts)

    # ------------------------------------------------------------------ http
    def _session(self, stream: bool = False) -> aiohttp.ClientSession:
        if stream:
            return aiohttp.ClientSession(timeout=self.timeout)
        # Non-streaming calls get a total deadline as well as per-socket
        # timeouts, so a trickling body cannot hold a request forever.
        timeout = aiohttp.ClientTimeout(
            total=self.timeout_s + 10.0,
            sock_connect=20,
            sock_read=self.timeout_s,
        )
        return aiohttp.ClientSession(timeout=timeout)

    def _headers(self, token: str, stream: bool) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "User-Agent": USER_AGENT,
        }

    async def _classify(self, resp: aiohttp.ClientResponse, account: Account) -> UpstreamFailure:
        status = resp.status
        detail = ""
        codes: set[str] = set()
        try:
            text = await resp.text()
            try:
                body = json.loads(text)
            except Exception:
                body = None
            if isinstance(body, dict):
                detail, codes = _extract_error_info(body)
            else:
                detail = text.strip()[:300]
        except Exception:
            detail = ""
        retry = _retry_after(resp)
        explicit_retry = _retry_after(resp, default=0.0, minimum=0.0)
        return _classify_failure(
            status, detail, codes, account.id, retry=retry, explicit_retry=explicit_retry,
        )

    async def _open(
        self,
        session: aiohttp.ClientSession,
        account: Account,
        raw_model: str,
        payload: dict[str, Any],
        stream: bool,
    ) -> aiohttp.ClientResponse:
        url = _url_for(self.base_url, account.account_id, CHAT_PATH if account.account_id else PUBLIC_CHAT_PATH)
        body = dict(payload)
        body["model"] = raw_model
        body["stream"] = bool(stream)
        return await session.post(url, json=body, headers=self._headers(account.api_token, stream))

    # ------------------------------------------------------------- selection
    def _candidate_accounts(self, exclude: set[str]) -> list[Account]:
        now = time.time()
        accounts = [a for a in self.pool.accounts() if a.available(now) and a.id not in exclude]
        accounts.sort(key=lambda a: (a.uses, a.last_used_at or 0.0, a.added_at))
        return accounts[: self.max_accounts]

    # ------------------------------------------------------------- execution
    async def complete(
        self,
        payload: dict[str, Any],
        model_names: Iterable[str],
        stream: bool = False,
    ) -> Completion:
        """Try every candidate model and up to ``max_accounts`` accounts.

        ``model_names`` is the ordered list of public names (``@grt/...``);
        combos pass their whole rotation order so a failure falls through to
        the next model.  Raises :class:`UpstreamError` when nothing succeeds.
        """
        offers = self.catalog.load()
        candidates: list[tuple[str, Offer]] = []
        for name in model_names:
            offer = offers.get(name)
            if offer is None:
                for key, value in offers.items():
                    if value.raw == name or key == name.removeprefix("@grt/"):
                        offer = value
                        break
            if offer is not None:
                candidates.append((name, offer))
        if not candidates:
            raise UpstreamError(UpstreamFailure(404, "no matching upstream offer", retryable=False))

        last = UpstreamError(UpstreamFailure(503, "no account in the pool is available right now"))
        session = self._session(stream=stream)
        handed_off = False
        try:
            for _name, offer in candidates:
                # Account exclusions are per model: a 400/404/422 rejection of
                # one model must not prevent the next fallback model from using
                # the same healthy account.
                tried: set[str] = set()
                for _ in range(self.max_accounts):
                    accounts = self._candidate_accounts(tried)
                    if not accounts:
                        break
                    account = accounts[0]
                    tried.add(account.id)
                    if session.closed:
                        # A rejected streaming prefetch closes its session;
                        # open a fresh one before the next account attempt.
                        session = self._session(stream=stream)
                    try:
                        resp = await self._open(session, account, offer.raw, payload, stream)
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        failure = UpstreamFailure(
                            502,
                            f"network error: {exc.__class__.__name__}",
                            retryable=True,
                            park_seconds=TRANSIENT_PARK_S,
                            account_id=account.id,
                        )
                        self._apply_failure(failure)
                        last = UpstreamError(failure)
                        continue
                    if resp.status >= 400:
                        failure = await self._classify(resp, account)
                        resp.release()
                        self._apply_failure(failure)
                        last = UpstreamError(failure)
                        if not failure.retryable:
                            break
                        continue
                    if stream:
                        # Peek at the first bytes before committing: a 200
                        # carrying a JSON/SSE error envelope must still fall
                        # through to the next account or fallback model.
                        chunks = _ChunkStream(resp, account, self.pool, session)
                        try:
                            # First-event deadline: sock_read alone cannot stop a
                            # stream that trickles bytes without ever completing
                            # an SSE line, holding the route before commit.
                            await asyncio.wait_for(chunks.prefetch(), timeout=self.timeout_s)
                        except UpstreamStreamError as exc:
                            # _ChunkStream._fail already parked/burned the
                            # account and closed the session.
                            last = exc
                            continue
                        except asyncio.TimeoutError:
                            failure = UpstreamFailure(
                                502,
                                f"stream first event timeout after {self.timeout_s:g}s",
                                retryable=True,
                                park_seconds=TRANSIENT_PARK_S,
                                account_id=account.id,
                            )
                            try:
                                await chunks.aclose()
                            except Exception:
                                pass
                            self._apply_failure(failure)
                            last = UpstreamError(failure)
                            continue
                        except BaseException:
                            try:
                                await chunks.aclose()
                            except Exception:
                                pass
                            raise
                        # The response body is read after this method returns,
                        # so the session stays alive until the iterator
                        # finishes or its ``aclose`` is awaited.
                        handed_off = True
                        return Completion(
                            stream=True,
                            chunks=chunks,
                            account=account,
                            model=offer.raw,
                        )
                    try:
                        text = await resp.text()
                        data = json.loads(text)
                        if not isinstance(data, dict):
                            raise ValueError("response JSON is not an object")
                    except Exception:
                        failure = UpstreamFailure(
                            502, "upstream returned a malformed response",
                            retryable=True, park_seconds=TRANSIENT_PARK_S,
                            account_id=account.id,
                        )
                        self._apply_failure(failure)
                        last = UpstreamError(failure)
                        continue
                    finally:
                        resp.release()
                    failure = _envelope_failure(data, account.id)
                    if failure is None and not isinstance(data.get("choices"), list):
                        failure = UpstreamFailure(
                            502, "upstream returned a response without choices",
                            retryable=True, park_seconds=TRANSIENT_PARK_S,
                            account_id=account.id,
                        )
                    if failure is not None:
                        self._apply_failure(failure)
                        last = UpstreamError(failure)
                        continue
                    self.pool.mark_success(account.id)
                    return Completion(stream=False, data=data, account=account, model=offer.raw)
        finally:
            if not handed_off:
                await session.close()
        # If nothing is available because every remaining account is parked
        # (quota/rate-limit cooldown), surface that as 429 with the shortest
        # remaining wait instead of a generic 503.
        if last.failure.status not in (400, 404, 422, 500, 502, 504):
            wait = self._pool_wait()
            if wait is not None:
                last = UpstreamError(UpstreamFailure(
                    429,
                    "all pooled accounts are cooling down",
                    retryable=True,
                    park_seconds=wait,
                ))
        raise last

    def _pool_wait(self) -> float | None:
        """Shortest remaining park window when zero accounts are available."""
        now = time.time()
        accounts = self.pool.accounts()
        if any(a.available(now) for a in accounts):
            return None
        waits = [
            a.until - now
            for a in accounts
            if a.state == "parked" and a.until and a.until > now
        ]
        return min(waits) if waits else None

    def _apply_failure(self, failure: UpstreamFailure) -> None:
        if not failure.account_id:
            return
        if failure.burn:
            self.pool.burn(failure.account_id, failure.message)
        elif failure.park_seconds is not None:
            self.pool.park(failure.account_id, failure.park_seconds, failure.message)

    # -------------------------------------------------------------- catalog
    async def refresh_models(self, account: Account | None = None) -> list[str]:
        """Fetch the upstream model list and merge it into the catalog.

        Without an account only the public model list is attempted; Cloudflare
        currently answers 404 for the public paths, so callers fall back to the
        built-in default offers instead of surfacing a hard failure.
        """
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if account is not None and account.api_token:
            headers["Authorization"] = f"Bearer {account.api_token}"
        last_error: Exception | None = None
        async with self._session() as session:
            for template in MODELS_PATHS:
                account_id = account.account_id if account else ""
                if "{account_id}" in template and not account_id:
                    continue
                if account is None and "public" not in template:
                    continue
                url = _url_for(self.base_url, account_id, template)
                try:
                    async with session.get(url, headers=headers) as resp:
                        if resp.status >= 400:
                            last_error = UpstreamError(UpstreamFailure(resp.status, f"models request failed ({resp.status})"))
                            continue
                        payload = await resp.json(content_type=None)
                except Exception as exc:  # network or JSON failure
                    last_error = exc
                    continue
                ids = parse_model_ids(payload)
                if ids:
                    self.catalog.ingest(ids)
                    return ids
        if account is None:
            return []
        if last_error is not None:
            raise last_error if isinstance(last_error, Exception) else RuntimeError(str(last_error))
        return []


class UpstreamStreamError(UpstreamError):
    """A streaming response that carries an error envelope/event."""


class _ChunkStream:
    """Async iterator owning one streaming upstream response.

    ``prefetch`` reads enough of the opening bytes to detect an HTTP-200 error
    envelope or an SSE error event *before* the caller commits to this route,
    so ``Upstream.complete`` can still fail over to another account/model.
    ``aclose`` always releases the response and closes the HTTP session, even
    when the iterator was never started (for example because writing response
    headers failed) or the consumer stopped mid-stream.
    """

    def __init__(
        self,
        resp: aiohttp.ClientResponse,
        account: Account,
        pool: Pool,
        session: aiohttp.ClientSession,
    ) -> None:
        self._resp = resp
        self._account = account
        self._pool = pool
        self._session = session
        self._iter = resp.content.iter_any()
        self._first: bytes | None = None
        self._closed = False
        self._done = False
        self._saw_data = False
        self._failed = False
        # Partial trailing SSE line carried between chunks for error scans.
        self._pending = bytearray()

    def __aiter__(self) -> "_ChunkStream":
        return self

    async def _close_transport(self) -> None:
        try:
            self._resp.close()
        except Exception:
            pass
        try:
            await self._session.close()
        except Exception:
            pass

    def _apply(self, failure: UpstreamFailure) -> None:
        try:
            if failure.burn:
                self._pool.burn(self._account.id, failure.message)
            elif failure.park_seconds is not None:
                self._pool.park(self._account.id, failure.park_seconds, failure.message)
        except Exception:
            pass

    async def _fail(self, failure: UpstreamFailure) -> UpstreamStreamError:
        self._failed = True
        self._closed = True
        self._apply(failure)
        await self._close_transport()
        return UpstreamStreamError(failure)

    async def _next_raw(self) -> bytes:
        try:
            chunk = await self._iter.__anext__()
        except StopAsyncIteration:
            return b""
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            failure = UpstreamFailure(
                502,
                f"stream transport error: {exc.__class__.__name__}",
                retryable=True,
                park_seconds=TRANSIENT_PARK_S,
                account_id=self._account.id,
            )
            raise await self._fail(failure) from None
        except BaseException:
            await self.aclose()
            raise
        return bytes(chunk or b"")

    def _scan_lines(self, data: bytes) -> UpstreamFailure | None:
        for raw in data.splitlines():
            stripped = raw.strip()
            if not stripped.startswith(b"data:"):
                continue
            payload = stripped[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                event = json.loads(payload.decode("utf-8", "replace"))
            except Exception:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("choices"):
                continue
            if not (event.get("error") or event.get("success") is False or event.get("errors")):
                continue
            detail, codes = _extract_error_info(event)
            return _classify_failure(502, detail, codes, self._account.id)
        return None

    def _json_body_failure(self, body: dict[str, Any]) -> UpstreamFailure | None:
        if isinstance(body.get("choices"), list):
            return None
        if not (body.get("error") or body.get("success") is False or body.get("errors")):
            return None
        detail, codes = _extract_error_info(body)
        return _classify_failure(502, detail, codes, self._account.id)

    async def prefetch(self) -> None:
        """Read the opening bytes; raise if they are an error or empty."""
        buf = bytearray()
        while True:
            chunk = await self._next_raw()
            if not chunk:
                break
            buf.extend(chunk)
            stripped = bytes(buf).lstrip()
            if not stripped:
                continue
            if stripped.startswith(b"{"):
                try:
                    body = json.loads(stripped.decode("utf-8", "replace"))
                except Exception:
                    body = None
                if body is not None:
                    if isinstance(body, dict):
                        failure = self._json_body_failure(body)
                        if failure is not None:
                            raise await self._fail(failure)
                    break
                if len(buf) >= STREAM_PREFETCH_MAX:
                    failure = UpstreamFailure(
                        502, "upstream returned an oversized or malformed response",
                        retryable=True, park_seconds=TRANSIENT_PARK_S,
                        account_id=self._account.id,
                    )
                    raise await self._fail(failure)
                continue
            text = bytes(buf)
            if b"\n" in text:
                if text.endswith((b"\n", b"\r")):
                    complete = text
                else:
                    complete = text[: text.rfind(b"\n") + 1]
                failure = self._scan_lines(complete)
                if failure is not None:
                    raise await self._fail(failure)
                break
            if len(buf) >= STREAM_PREFETCH_MAX:
                failure = self._scan_lines(text)
                if failure is None:
                    failure = UpstreamFailure(
                        502, "upstream stream sent an oversized first event",
                        retryable=True, park_seconds=TRANSIENT_PARK_S,
                        account_id=self._account.id,
                    )
                raise await self._fail(failure)
        if not buf:
            failure = UpstreamFailure(
                502, "upstream returned an empty stream",
                retryable=True, park_seconds=TRANSIENT_PARK_S,
                account_id=self._account.id,
            )
            raise await self._fail(failure)
        self._first = bytes(buf)
        self._saw_data = True

    async def __anext__(self) -> bytes:
        if self._closed:
            raise StopAsyncIteration
        if self._first is not None:
            chunk = self._first
            self._first = None
            return chunk
        while True:
            chunk = await self._next_raw()
            if not chunk:
                self._done = True
                await self.aclose()
                raise StopAsyncIteration
            # Inspect complete SSE lines for mid-stream error events.  The
            # original bytes are still yielded unchanged to the caller.
            self._pending.extend(chunk)
            text = bytes(self._pending)
            if text.endswith((b"\n", b"\r")):
                complete = text
                tail = b""
            else:
                idx = max(text.rfind(b"\n"), text.rfind(b"\r"))
                complete = text[: idx + 1] if idx >= 0 else b""
                tail = text[idx + 1:]
            failure = self._scan_lines(complete)
            if failure is not None:
                raise await self._fail(failure)
            # Keep only a bounded partial line tail between chunks.
            self._pending = bytearray(tail[-65536:])
            return chunk

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._first = None
        if self._done and self._saw_data and not self._failed:
            try:
                self._pool.mark_success(self._account.id)
            except Exception:
                pass
        await self._close_transport()


def _retry_after(
    resp: aiohttp.ClientResponse, default: float = 60.0, minimum: float = 5.0,
) -> float:
    """Parse ``Retry-After`` (delta seconds or HTTP-date), clamped to sane bounds."""
    raw = (resp.headers.get("Retry-After") or "").strip()
    value: float | None = None
    if raw:
        try:
            value = float(raw)
        except ValueError:
            try:
                moment = parsedate_to_datetime(raw)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                value = moment.timestamp() - time.time()
            except Exception:
                value = None
    if value is None or value != value:  # None or NaN
        value = default
    return min(7 * 86400.0, max(float(minimum), float(value)))


def _seconds_until_utc_midnight(now: float | None = None) -> float:
    """Seconds until the next 00:00 UTC (daily free bucket reset), plus slack."""
    stamp = time.time() if now is None else float(now)
    remaining = 86400.0 - (stamp % 86400.0)
    return max(5.0, min(86400.0, remaining + 5.0))


def _is_daily_quota_failure(status: int, lower_detail: str, codes: Iterable[str]) -> bool:
    if any(str(code) in DAILY_QUOTA_CODES for code in codes):
        return True
    if any(phrase in lower_detail for phrase in DAILY_QUOTA_PHRASES):
        return True
    return "daily" in lower_detail and any(
        word in lower_detail for word in ("neuron", "quota", "allocation", "limit")
    )


def _is_permanent_auth_failure(status: int, lower_detail: str, codes: Iterable[str]) -> bool:
    if any(str(code) in AUTH_BURN_CODES for code in codes):
        return True
    if any(phrase in lower_detail for phrase in AUTH_BURN_PHRASES):
        return True
    # A bare 401 is an authentication failure.  A bare 403 is too often an
    # edge/WAF refusal to burn on; keep it parked and retryable.
    return status == 401


def _classify_failure(
    status: int,
    detail: str,
    codes: Iterable[str],
    account_id: str = "",
    *,
    retry: float = 60.0,
    explicit_retry: float = 0.0,
) -> UpstreamFailure:
    """Map an HTTP status or an in-body error envelope to one failure policy."""
    codes = set(codes or ())
    detail = (detail or "").strip()[:300]
    lower = detail.lower()
    if _is_daily_quota_failure(status, lower, codes):
        # A daily free bucket resets at 00:00 UTC.  If an explicit
        # Retry-After is even longer, respect that instead.
        wait = max(_seconds_until_utc_midnight(), explicit_retry)
        return UpstreamFailure(
            429, detail or "daily free allocation exhausted",
            retryable=True, park_seconds=wait, account_id=account_id,
        )
    if status in (401, 403) or "invalid api token" in lower or "authentication" in lower:
        if _is_permanent_auth_failure(status, lower, codes):
            return UpstreamFailure(
                status if status in (401, 403) else 401,
                detail or "authentication failed",
                retryable=True, burn=True, account_id=account_id,
            )
        wait = explicit_retry if explicit_retry > 0 else AUTH_PARK_S
        return UpstreamFailure(
            status if status in (401, 403) else 403,
            detail or f"upstream refused the request ({status})",
            retryable=True, park_seconds=wait, account_id=account_id,
        )
    if status == 429 or "rate limit" in lower or "quota" in lower or "neuron" in lower:
        return UpstreamFailure(
            429, detail or "rate limited",
            retryable=True, park_seconds=retry, account_id=account_id,
        )
    if status in (400, 404, 422):
        return UpstreamFailure(
            status, detail or f"upstream rejected the request ({status})",
            retryable=False, account_id=account_id,
        )
    return UpstreamFailure(
        status if status >= 400 else 502, detail or f"upstream error ({status})",
        retryable=True, park_seconds=TRANSIENT_PARK_S, account_id=account_id,
    )


def _envelope_failure(body: dict[str, Any], account_id: str) -> UpstreamFailure | None:
    """Return a failure when an HTTP-2xx JSON body is an error envelope."""
    if isinstance(body.get("choices"), list):
        return None
    if not (body.get("error") or body.get("success") is False or body.get("errors")):
        return None
    detail, codes = _extract_error_info(body)
    return _classify_failure(502, detail, codes, account_id)


def _extract_error_codes(body: dict[str, Any]) -> set[str]:
    codes: set[str] = set()

    def add(value: Any) -> None:
        if value is None or isinstance(value, bool):
            return
        text = str(value).strip()
        if text:
            codes.add(text)

    errors = body.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict):
                add(item.get("code"))
    err = body.get("error")
    if isinstance(err, dict):
        add(err.get("code"))
        add(err.get("status"))
        errs = err.get("errors")
        if isinstance(errs, list):
            for item in errs:
                if isinstance(item, dict):
                    add(item.get("code"))
    add(body.get("code"))
    return codes


def _extract_error_info(body: dict[str, Any]) -> tuple[str, set[str]]:
    codes = _extract_error_codes(body)
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            message = first.get("message") or first.get("code") or first
            detail = str(message)[:300]
            if "message" in first and first.get("code") is not None:
                detail = f"{detail} (code {first.get('code')})"[:300]
            return detail, codes
        return str(first)[:300], codes
    err = body.get("error")
    if isinstance(err, dict):
        detail = str(err.get("message") or err.get("type") or err)[:300]
        if err.get("code") is not None and str(err.get("code")) not in detail:
            detail = f"{detail} (code {err.get('code')})"[:300]
        return detail, codes
    if isinstance(err, str):
        return err[:300], codes
    if isinstance(body.get("message"), str):
        return body["message"][:300], codes
    return json.dumps(body, separators=(",", ":"))[:300], codes


def _extract_error(body: dict[str, Any]) -> str:
    """Backward-compatible message-only extractor."""
    return _extract_error_info(body)[0]


# --------------------------------------------------------------- normalising
ALLOWED_PARAMS = {
    "messages",
    "tools",
    "tool_choice",
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "response_format",
    "parallel_tool_calls",
    "reasoning_effort",
}


def build_payload(
    body: dict[str, Any],
    caveman: str = "off",
    rtk: bool = False,
    ponytail: str = "off",
) -> dict[str, Any]:
    """Pick the upstream-supported fields from an incoming chat request."""
    from .prompts import apply_to_messages

    payload: dict[str, Any] = {}
    for key in ALLOWED_PARAMS:
        if key in body and body[key] is not None:
            payload[key] = body[key]
    messages = payload.get("messages")
    if not isinstance(messages, list):
        messages = []
    payload["messages"] = apply_to_messages(messages, caveman=caveman, rtk=rtk, ponytail=ponytail)
    if not payload["messages"]:
        payload["messages"] = [{"role": "user", "content": ""}]
    return payload


class _ProbeCatalog:
    """In-memory catalog with the known-good default offers.

    The probe must not depend on ``store/catalog.json``: a fresh install (or a
    failed earlier catalogue refresh) leaves it empty and every probe would
    otherwise fail with ``no matching upstream offer`` even for a valid token.
    """

    def load(self) -> dict[str, Offer]:
        from .catalog import DEFAULT_OFFERS, short_name

        return {short_name(raw): Offer(slot=slot, raw=raw) for raw, slot in DEFAULT_OFFERS}

    def seed(self) -> dict[str, Offer]:
        return self.load()


PROBE_MODELS = ("@grt/qwen3.8-27b", "@grt/gemma-4-26b-a4b-it")


def _probe_attempts() -> int:
    try:
        return max(1, int(os.environ.get("GRETONG_PROBE_ATTEMPTS", "3") or 3))
    except ValueError:
        return 3


def _probe_delay() -> float:
    try:
        return max(0.0, float(os.environ.get("GRETONG_PROBE_DELAY", "4") or 4))
    except ValueError:
        return 4.0


async def probe_account(
    account: Account,
    base_url: str | None = None,
    models: Iterable[str] | None = None,
    attempts: int | None = None,
) -> tuple[bool, str]:
    """Verify a token by asking a tiny model to say ok (used after farming).

    A freshly minted Cloudflare token can take several seconds to propagate,
    so retryable authentication/network failures are retried (3 attempts by
    default, 4 s apart) and the probe walks the fallback models when a model
    offer is rejected.
    """
    upstream = Upstream(
        pool=_ProbePool(account),
        catalog=_ProbeCatalog(),  # type: ignore[arg-type]
        base_url=base_url,
        timeout_s=45.0,
        max_accounts=1,
    )
    payload = {"messages": [{"role": "user", "content": "say ok"}], "max_tokens": 8}
    model_list = list(models) if models is not None else list(PROBE_MODELS)
    tries = max(1, attempts if attempts is not None else _probe_attempts())
    delay = _probe_delay()
    last_error = "the new token did not answer"
    for attempt in range(tries):
        retryable = False
        for model in model_list:
            try:
                result = await upstream.complete(payload, [model], stream=False)
            except UpstreamError as exc:
                last_error = exc.failure.message
                status = exc.failure.status
                lower = last_error.lower()
                if "no matching upstream offer" in lower:
                    continue
                if status in (400, 404) and ("model" in lower or "no such" in lower or "not found" in lower):
                    continue
                retryable = bool(exc.failure.retryable) or status in (401, 403, 429, 502, 503)
                break
            except Exception as exc:  # network
                last_error = str(exc)
                retryable = True
                break
            if result.data is None:
                last_error = "the new token did not answer"
                retryable = True
                break
            return True, ""
        if not retryable or attempt + 1 >= tries:
            break
        await asyncio.sleep(delay)
    return False, last_error


class _ProbePool(Pool):
    """Minimal in-memory pool used by :func:`probe_account`."""

    def __init__(self, account: Account) -> None:
        self._account = account

    def accounts(self) -> list[Account]:
        return [self._account]

    def mark_success(self, account_id: str) -> Account | None:
        return self._account

    def park(self, account_id: str, seconds: float, reason: str = "") -> Account | None:
        return self._account

    def burn(self, account_id: str, reason: str = "") -> Account | None:
        return self._account
