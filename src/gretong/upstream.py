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
        self.timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=timeout_s)
        self.max_accounts = max(1, max_accounts)

    # ------------------------------------------------------------------ http
    def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(timeout=self.timeout)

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
        try:
            text = await resp.text()
            try:
                body = json.loads(text)
            except Exception:
                body = None
            if isinstance(body, dict):
                detail = _extract_error(body)
            else:
                detail = text.strip()[:300]
        except Exception:
            detail = ""
        lower = detail.lower()
        if status in (401, 403) or "invalid api token" in lower or "authentication" in lower:
            return UpstreamFailure(status, detail or "authentication failed", retryable=True, burn=True, account_id=account.id)
        if status == 429 or "rate limit" in lower or "quota" in lower or "neuron" in lower:
            retry = _retry_after(resp)
            return UpstreamFailure(status, detail or "rate limited", retryable=True, park_seconds=retry, account_id=account.id)
        if status in (400, 404, 422):
            return UpstreamFailure(status, detail or f"upstream rejected the request ({status})", retryable=False, account_id=account.id)
        return UpstreamFailure(status, detail or f"upstream error ({status})", retryable=True, account_id=account.id)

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

        tried: set[str] = set()
        last = UpstreamError(UpstreamFailure(503, "no account in the pool is available right now"))
        session = self._session()
        handed_off = False
        try:
            for _name, offer in candidates:
                for _ in range(self.max_accounts):
                    accounts = self._candidate_accounts(tried)
                    if not accounts:
                        break
                    account = accounts[0]
                    tried.add(account.id)
                    try:
                        resp = await self._open(session, account, offer.raw, payload, stream)
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        last = UpstreamError(UpstreamFailure(502, f"network error: {exc.__class__.__name__}", account_id=account.id))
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
                        # The response body is read after this method returns, so
                        # the session must stay alive until the iterator finishes.
                        handed_off = True
                        return Completion(
                            stream=True,
                            chunks=self._iter_chunks(resp, account, session),
                            account=account,
                            model=offer.raw,
                        )
                    try:
                        text = await resp.text()
                        data = json.loads(text)
                    except Exception:
                        resp.release()
                        last = UpstreamError(UpstreamFailure(502, "upstream returned a malformed response", account_id=account.id))
                        continue
                    finally:
                        resp.release()
                    self.pool.mark_success(account.id)
                    return Completion(stream=False, data=data, account=account, model=offer.raw)
        finally:
            if not handed_off:
                await session.close()
        # If nothing is available because every remaining account is parked
        # (quota/rate-limit cooldown), surface that as 429 with the shortest
        # remaining wait instead of a generic 503.
        if last.failure.status not in (400, 404, 422):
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

    async def _iter_chunks(
        self,
        resp: aiohttp.ClientResponse,
        account: Account,
        session: aiohttp.ClientSession,
    ) -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.content.iter_any():
                if chunk:
                    yield chunk
            self.pool.mark_success(account.id)
        finally:
            resp.release()
            await session.close()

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


def _retry_after(resp: aiohttp.ClientResponse) -> float:
    raw = resp.headers.get("Retry-After")
    if raw:
        try:
            return max(5.0, float(raw))
        except ValueError:
            pass
    return 60.0


def _extract_error(body: dict[str, Any]) -> str:
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            return str(first.get("message") or first.get("code") or first)[:300]
    err = body.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("type") or err)[:300]
    if isinstance(err, str):
        return err[:300]
    if isinstance(body.get("message"), str):
        return body["message"][:300]
    return json.dumps(body, separators=(",", ":"))[:300]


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
