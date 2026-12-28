"""Standalone OpenAI-compatible relay for the gretong III engine.

This is the proper replacement for the old static ``relay.py`` script that
lived beside the III CLI.  It is built from the standard library only (no
aiohttp required), so it can run under a bare Python 3.10+ interpreter or as a
Windows service next to the CLI:

    gretong relay --port 30200

Endpoints
---------
* ``GET  /v1/models``             live free-model catalog (dynamic)
* ``POST /v1/chat/completions``   OpenAI chat completions, stream or JSON
* ``GET  /health`` (or ``/``)     relay, CLI, model catalog and exit state

The model catalog is refreshed from the upstream feed and intersected with the
models the installed III CLI advertises.  Stale model names in existing
clients/combos are mapped to the closest live model (or the default model)
unless ``III_STRICT_MODELS=1`` is set.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import logging.handlers
import math
import os
import queue
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .config import PASSTHROUGH_HEADER, PASSTHROUGH_VALUE, Config
from .iii import IiiCatalog, IiiConfig, IiiEngine, IiiError, IiiRuntime, classify_iii_error, effective_exits, is_iii_model
from .paths import ensure_home, logs_dir

MAX_BODY = 32 * 1024 * 1024
# Bounded queue between the async chunk pump and the handler thread.  A slow
# client applies backpressure all the way to the upstream HTTP session instead
# of letting either queue grow without bound.
STREAM_QUEUE_MAX = 64
# Fallback SSE peek: refuse to buffer an unbounded first line/event.
MAX_SSE_PEEK_BYTES = 512 * 1024
SSE_PEEK_SECONDS = 30.0
_FILE_LOGGER: logging.Logger | None = None


class _TolerantRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotate when possible, keep appending when another process pins the file.

    Several relay/gateway processes can share ``logs/relay.log``.  On Windows,
    renaming a log held open by another process raises ``PermissionError``;
    swallowing that keeps logging alive instead of printing a traceback to
    stderr for every record after the size threshold is reached.
    """

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            if self.stream is None:
                try:
                    self.stream = self._open()
                except OSError:
                    pass


def log(message: str) -> None:
    sys.stdout.write(f"[{time.strftime('%H:%M:%S')}] {message}\n")
    sys.stdout.flush()
    if _FILE_LOGGER is not None:
        try:
            _FILE_LOGGER.info("[%s] %s", time.strftime("%Y-%m-%d %H:%M:%S"), message)
        except Exception:
            pass


def setup_file_logging() -> None:
    """Tee relay logs into a rotating ``logs/relay.log`` file."""
    global _FILE_LOGGER
    if _FILE_LOGGER is not None:
        return
    try:
        ensure_home()
        logs_dir().mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("gretong.relay")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = _TolerantRotatingFileHandler(
            logs_dir() / "relay.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        _FILE_LOGGER = logger
    except Exception:
        _FILE_LOGGER = None


def _compact(payload: Any) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def prepare_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Forward the caller's request verbatim (context included).

    Local system-prompt modes (``caveman``/``rtk``/``ponytail``) are a gateway
    preference for local clients and are deliberately *not* applied here:
    a remote caller's messages are its own context and must not be rewritten.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        messages = []
    messages = [dict(m) if isinstance(m, dict) else m for m in messages]
    if not messages:
        messages = [{"role": "user", "content": ""}]
    out: dict[str, Any] = {"messages": messages}
    # Forward function-calling and generation options to the engine (the
    # direct HTTP transport passes them to upstream natively).
    for key in (
        "tools", "tool_choice", "max_tokens", "max_completion_tokens",
        "temperature", "top_p", "stop", "presence_penalty", "frequency_penalty",
        "seed", "response_format", "parallel_tool_calls", "reasoning_effort",
        "stream_options", "n", "logit_bias", "user",
    ):
        if key in body and body[key] is not None:
            out[key] = body[key]
    return out


def resolve_relay_model(
    catalog: IiiCatalog, cfg: IiiConfig, raw: Any
) -> tuple[str | None, str]:
    """Return ``(model_id, mapping)`` for a model requested via the relay.

    ``mapping`` is one of ``exact``, ``fuzzy``, ``default``, ``unknown`` or
    ``empty`` so callers can log why a request went to a particular model.
    """
    requested = str(raw or "").strip()
    if not requested:
        return catalog.default_id(), "default"
    exact = catalog.resolve_id(requested)
    if exact:
        return exact, "exact"
    if cfg.strict_models:
        return None, "unknown"
    fuzzy = catalog.fuzzy_id(requested)
    if fuzzy:
        return fuzzy, "fuzzy"
    fallback = catalog.default_id()
    return fallback, ("default" if fallback else "empty")


def error_payload(exc: Exception | str) -> tuple[int, dict[str, Any]]:
    detail = str(exc)
    status, code, kind, message, _retry_after = classify_iii_error(exc)
    return status, {
        "error": {
            "message": message,
            "type": kind,
            "code": code,
            "detail": detail[:500],
        }
    }


def relay_retry_headers(exc: Exception | str) -> dict[str, str] | None:
    _status, _code, _kind, _message, retry_after = classify_iii_error(exc)
    if retry_after is None:
        return None
    return {"Retry-After": str(max(1, int(math.ceil(float(retry_after)))))}


def fallback_endpoint(base_url: str) -> str:
    """Accept ``http://host:port``, ``.../v1`` or the full chat completions URL."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def relay_fallback_models(cfg: IiiConfig) -> list[str]:
    """Ordered fallback-gateway models (list plus legacy comma string)."""
    out: list[str] = []
    for item in list(getattr(cfg, "fallback_models", None) or []):
        name = str(item or "").strip()
        if name and name not in out:
            out.append(name)
    for part in str(cfg.fallback_model or "").replace("\n", ",").split(","):
        name = part.strip()
        if name and name not in out:
            out.append(name)
    return out


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address: tuple[str, int], runtime: IiiRuntime):
        super().__init__(address, RelayHandler)
        self.runtime = runtime
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="gretong-iii-loop", daemon=True
        )
        self._loop_ready = threading.Event()
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._last_sync_error = ""
        self.started_at = time.time()
        self._refresh_future: Any = None
        self.last_monitor_at = 0.0

    # ----------------------------------------------------------- event loop
    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._loop_ready.set()
        try:
            self.loop.run_forever()
        finally:
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            except Exception:
                pass
            self.loop.close()

    def start_loop(self) -> None:
        self._thread.start()
        self._loop_ready.wait(timeout=5)
        try:
            asyncio.run_coroutine_threadsafe(
                self.runtime.catalog.ensure_loaded(), self.loop
            ).result(timeout=35)
        except Exception:
            pass
        try:
            asyncio.run_coroutine_threadsafe(
                self.runtime.startup(), self.loop
            ).result(timeout=10)
        except Exception:
            pass
        if self._monitor_thread is None or not self._monitor_thread.is_alive():
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop, name="gretong-relay-monitor", daemon=True
            )
            self._monitor_thread.start()

    def _monitor_loop(self) -> None:
        """Periodic health logging and optional 9Router combo synchronisation."""
        first = True
        while not self._stop_event.is_set():
            try:
                cfg = IiiConfig.load()
            except Exception:
                cfg = IiiConfig()
            if cfg.sync_nine_router:
                try:
                    self.maybe_sync_nine_router(cfg)
                except Exception as exc:
                    message = f"{exc.__class__.__name__}: {exc}"
                    if message != self._last_sync_error:
                        self._last_sync_error = message
                        log(f"nine-router sync failed: {message[:200]}")
            if not first:
                try:
                    health = self.submit(self.runtime.engine.health(), timeout=15.0)
                    exits = ",".join(
                        f"{e.get('url')}={'up' if e.get('up') else 'down'}"
                        for e in health.get("exits", [])
                    ) or "none"
                    cat = health.get("models") or {}
                    stats = health.get("stats") or {}
                    log(
                        f"monitor exits=[{exits}] models={cat.get('count')} "
                        f"source={cat.get('source')} stale={cat.get('stale')} "
                        f"active={stats.get('active')} requests={stats.get('requests')} "
                        f"cooldowns={health.get('cooldowns')}"
                    )
                except Exception as exc:
                    log(f"monitor error: {exc.__class__.__name__}: {exc}")
            first = False
            self.last_monitor_at = time.time()
            interval = max(15.0, float(cfg.monitor_interval_s or 300.0))
            if self._stop_event.wait(interval):
                break

    def maybe_sync_nine_router(self, cfg: IiiConfig) -> dict[str, Any] | None:
        db = default_9router_db(cfg.nine_router_db)
        if db is None:
            return None
        ids = self.runtime.catalog.ids()
        if not ids:
            return None
        names = [f"{cfg.nine_router_prefix}/{mid}" for mid in ids]
        if current_combo_models(db, cfg.nine_router_combo) == names:
            self._last_sync_error = ""
            return None
        result = sync_nine_router_combo(
            db, ids, combo_name=cfg.nine_router_combo,
            prefix=cfg.nine_router_prefix, default_model=self.runtime.catalog.default_id() or "",
        )
        self._last_sync_error = ""
        log(
            f"nine-router combo {cfg.nine_router_combo!r} synced: "
            f"{len(result.get('old') or [])} -> {len(result.get('new') or [])} models "
            f"(backup {Path(str(result.get('backup'))).name})"
        )
        return result

    def stop_loop(self) -> None:
        self._stop_event.set()
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=1.5)
        try:
            asyncio.run_coroutine_threadsafe(
                self.runtime.shutdown(), self.loop
            ).result(timeout=5)
        except Exception:
            pass
        if self._refresh_future is not None:
            try:
                self._refresh_future.cancel()
            except Exception:
                pass
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    def submit(self, coro: Any, timeout: float = 60.0) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout=timeout)
        except BaseException:
            # Do not leave a timed-out completion/health coroutine running in
            # the event loop holding work slots or upstream connections.
            future.cancel()
            raise

    def maybe_refresh(self) -> None:
        try:
            cache = self.runtime.catalog.load_cache()
            fetched = float(cache.get("fetched_at") or 0)
            ttl = float(self.runtime.catalog.config_loader().models_ttl_s or 1800)
            if fetched and (time.time() - fetched) < ttl:
                return
            if self._refresh_future is None or self._refresh_future.done():
                self._refresh_future = asyncio.run_coroutine_threadsafe(
                    self.runtime.catalog.refresh(force=False), self.loop
                )
        except Exception:
            pass

    def handle_error(self, request: Any, client_address: Any) -> None:  # noqa: D401
        # Connection resets from clients are normal; do not spam stderr.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        log(f"request error: {exc!r}")


class RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Bound idle keep-alive and slow/stalled client reads and writes.
    timeout = 60.0
    server_version = f"gretong-iii-relay/{__version__}"
    server: RelayServer

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass

    # ------------------------------------------------------------- reply io
    def _json(self, code: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        data = _compact(payload)
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass

    def _not_found(self) -> None:
        self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    def _authorized(self) -> bool:
        cfg = self.server.runtime.catalog.config_loader()
        token = (cfg.relay_token or "").strip()
        if not token:
            return True
        raw = str(self.headers.get("Authorization") or "").strip()
        raw = raw[7:].strip() if raw.lower().startswith("bearer ") else ""
        if not raw:
            raw = str(self.headers.get("X-API-Key") or "").strip()
        if not raw:
            return False
        # compare_digest raises TypeError for non-ASCII str; compare bytes so
        # arbitrary header bytes simply fail authentication with a 401.
        return hmac.compare_digest(raw.encode("utf-8", "surrogatepass"), token.encode("utf-8", "surrogatepass"))

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self._json(
            401,
            {"error": {"message": "missing or invalid relay API key", "type": "authentication_error", "code": "invalid_api_key"}},
            headers={"WWW-Authenticate": "Bearer"},
        )
        return False

    # ------------------------------------------------------------------ GET
    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path in ("/v1/models", "/models") or path.endswith("/models"):
            self._models()
            return
        if path in ("/health", "/"):
            self._health()
            return
        self._not_found()

    def _models(self) -> None:
        if not self._require_auth():
            return
        srv = self.server
        srv.maybe_refresh()
        catalog = srv.runtime.catalog
        cache = catalog.load_cache()
        created = int(cache.get("fetched_at") or time.time())
        items = []
        for model in catalog.models():
            items.append({
                "id": model.id,
                "object": "model",
                "created": created,
                "owned_by": "opencode",
                "name": model.name or model.id,
                "context_length": model.context,
                "max_output_tokens": model.max_output,
                "modalities": list(model.modalities),
                "capabilities": {
                    "tools": bool(model.tools),
                    "reasoning": bool(model.reasoning),
                    "api": list(model.apis),
                },
                "source": model.source,
            })
        self._json(200, {"object": "list", "data": items})

    def _health(self) -> None:
        srv = self.server
        try:
            cfg = IiiConfig.load()
        except Exception:
            cfg = IiiConfig()
        try:
            health = srv.submit(srv.runtime.engine.health(), timeout=12.0)
            exits = [{"url": e.get("url"), "up": bool(e.get("up"))} for e in health.get("exits", [])]
            payload = {
                "ok": True,
                "service": "gretong-iii-relay",
                "version": __version__,
                "transport": health.get("transport"),
                "chat_url": health.get("chat_url"),
                "exit_pool": health.get("exit_pool", {}),
                "identity": health.get("identity", {}),
                "limit_retry": health.get("limit_retry", {}),
                "double_layer_script": health.get("double_layer_script", ""),
                "auto_egress": health.get("auto_egress", {}),
                "ip_fallback": health.get("ip_fallback", {}),
                "rotation": health.get("rotation", {}),
                "cli": bool(health.get("cli_exists")),
                "cli_exists": bool(health.get("cli_exists")),
                "exits": exits,
                "models": int(health.get("models", {}).get("count") or 0),
                "catalog": health.get("models", {}),
                "stats": health.get("stats", {}),
                "cooldowns": health.get("cooldowns", {}),
                "direct_available": health.get("direct_available", True),
                "max_parallel": health.get("max_parallel"),
                "timeout_s": health.get("timeout_s"),
                "max_queue": health.get("max_queue"),
                "queue_timeout_s": health.get("queue_timeout_s"),
                "queue": health.get("queue", {}),
                "limit_cooldown_s": health.get("limit_cooldown_s"),
                "fallback": (lambda models: {
                    "enabled": bool((cfg.fallback_base_url or "").strip() and models),
                    "first": bool(cfg.fallback_first),
                    "model": cfg.fallback_model or (models[0] if models else ""),
                    "models": models,
                    "url": cfg.fallback_base_url,
                })(relay_fallback_models(cfg)),
                "auth": bool((cfg.relay_token or "").strip()),
                "monitor": {
                    "interval_s": cfg.monitor_interval_s,
                    "last_check_at": srv.last_monitor_at,
                    "sync_nine_router": cfg.sync_nine_router,
                    "last_sync_error": srv._last_sync_error,
                },
                "uptime_s": round(time.time() - srv.started_at, 1),
            }
        except Exception as exc:
            payload = {
                "ok": False,
                "service": "gretong-iii-relay",
                "version": __version__,
                "cli": cfg.cli_exists,
                "exits": [],
                "models": len(srv.runtime.catalog.models()),
                "error": str(exc)[:300],
            }
            self._json(503, payload)
            return
        self._json(200, payload)

    # ----------------------------------------------------------------- POST
    def _read_body(self) -> bytes | None:
        def fail(status: int, message: str) -> None:
            # Unread body bytes would otherwise be parsed as the next request
            # on this keep-alive connection.
            self.close_connection = True
            self._json(status, {"error": {"message": message, "type": "invalid_request_error"}})

        raw_length = self.headers.get("Content-Length")
        if raw_length is not None:
            try:
                length = int(raw_length)
            except ValueError:
                fail(400, "invalid Content-Length")
                return None
            if length < 0:
                fail(400, "invalid Content-Length")
                return None
            if length > MAX_BODY:
                fail(413, "request body too large")
                return None
            if length == 0:
                return b"{}"
            try:
                data = self.rfile.read(length)
            except (TimeoutError, OSError):
                fail(408, "request body timeout")
                return None
            if len(data) < length:
                fail(400, "incomplete request body")
                return None
            return data
        if str(self.headers.get("Transfer-Encoding", "")).lower() != "chunked":
            return b"{}"
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    fail(400, "malformed chunked request body")
                    return None
                size_text = line.split(b";", 1)[0]
                try:
                    size = int(size_text, 16)
                except ValueError:
                    fail(400, "malformed chunked request body")
                    return None
                if size < 0:
                    fail(400, "malformed chunked request body")
                    return None
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > MAX_BODY:
                    fail(413, "request body too large")
                    return None
                data = self.rfile.read(size)
                if len(data) != size:
                    fail(400, "incomplete request body")
                    return None
                crlf = self.rfile.read(2)
                if crlf not in (b"\r\n", b"\n"):
                    fail(400, "malformed chunked request body")
                    return None
                chunks.append(data)
        except (TimeoutError, OSError):
            fail(408, "request body timeout")
            return None
        return b"".join(chunks)

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/")
        # NineRouter and other clients build the path from the provider
        # transport, so accept any path ending in chat/completions.
        if not path.endswith("chat/completions"):
            self._not_found()
            return
        if not self._require_auth():
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            self._json(400, {"error": {"message": "invalid JSON", "type": "invalid_request_error", "code": "invalid_json"}})
            return
        if not isinstance(body, dict):
            self._json(400, {"error": {"message": "invalid JSON", "type": "invalid_request_error", "code": "invalid_json"}})
            return

        srv = self.server
        cfg = srv.runtime.catalog.config_loader()
        requested = body.get("model")
        explicit_iii = is_iii_model(requested)
        fallback_models = relay_fallback_models(cfg)
        fallback_ready = bool((cfg.fallback_base_url or "").strip() and fallback_models)
        # An explicit III model (``@grt/iii/...``, ``iii/...``, ``opencode/...``,
        # ``oc/...``) always goes to the III engine; Workers-first is only for
        # requests that did not name an opencode model.
        prefer_fallback = bool(cfg.fallback_first and fallback_ready and not explicit_iii)
        if not srv.runtime.catalog.models() and not prefer_fallback:
            self._json(503, {"error": {"message": "no III models are available", "type": "service_unavailable", "code": "iii_no_models"}})
            return
        model_id: str | None = None
        mapping = "empty"
        if srv.runtime.catalog.models():
            model_id, mapping = resolve_relay_model(srv.runtime.catalog, cfg, requested)
        if not model_id and not prefer_fallback:
            self._json(404, {
                "error": {
                    "message": f"model {requested or '(default)'} is not available",
                    "type": "invalid_request_error",
                    "code": "model_not_found",
                }
            })
            return

        payload = prepare_payload(body)
        stream = bool(body.get("stream"))
        log_model = model_id or (fallback_models[0] if fallback_models else cfg.fallback_model)
        log(f"chat model={requested!r} -> {log_model} ({mapping}) stream={stream}")

        # Workers-first mode: serve from the sibling gateway (Workers AI pool)
        # before touching the local opencode CLI, so remote clients never get
        # the CLI's local agent/workspace behaviour unless the pool is down.
        tried_fallback = False
        prefer_fallback_failed = False
        if prefer_fallback:
            tried_fallback = True
            if self._relay_fallback(None, payload, cfg, stream):
                return
            prefer_fallback_failed = True
        if not model_id:
            self._json(503, {
                "error": {
                    "message": "no route is currently available",
                    "type": "service_unavailable",
                    "code": "iii_no_models",
                }
            })
            return
        try:
            if stream:
                self._chat_stream(model_id, payload, cfg)
            else:
                self._chat_json(model_id, payload, cfg)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            return
        except IiiError as exc:
            # In fallback-first mode the gateway is primary.  If its fallback
            # failed transiently (e.g. a 429 from the Workers pool) and the
            # direct lane could not serve either, give the gateway one more
            # try before returning the aggregate III error.
            if (
                not explicit_iii
                and (not tried_fallback or prefer_fallback_failed)
                and self._relay_fallback(exc, payload, cfg, stream)
            ):
                return
            self._complete_error(exc, model_id)
        except Exception as exc:  # pragma: no cover - defensive
            status, err = error_payload(exc)
            self._json(status, err, headers=relay_retry_headers(exc))

    def _complete_error(self, exc: Exception, model_id: str) -> None:
        status, payload = error_payload(exc)
        detail = str(exc).replace("\n", " ")[:160]
        log(f"  failed model={model_id} status={status} detail={detail}")
        self._json(status, payload, headers=relay_retry_headers(exc))

    def _relay_fallback(self, exc: IiiError | None, payload: dict[str, Any], cfg: IiiConfig, stream: bool) -> bool:
        """Forward to a sibling gateway (Workers AI / combos).

        Called either first (``fallback_first``, ``exc`` is ``None``) or after
        III quota/availability errors.  Stdlib-only (urllib) so the relay still
        runs without aiohttp.  Each configured fallback model is tried in order;
        a model only counts as served once a usable JSON body or the first
        non-error SSE event has been seen, so an HTTP 200 SSE error from the
        gateway still falls through to the next model and then the direct lane.
        """
        base = (cfg.fallback_base_url or "").strip()
        models = relay_fallback_models(cfg)
        if not base or not models:
            return False
        if exc is not None:
            status_original, _ = error_payload(exc)
            if status_original not in (429, 503):
                return False
        for model in models:
            if self._relay_fallback_model(exc, payload, cfg, stream, base, model):
                return True
        return False

    def _relay_fallback_model(
        self, exc: IiiError | None, payload: dict[str, Any], cfg: IiiConfig,
        stream: bool, base: str, model: str,
    ) -> bool:
        url = fallback_endpoint(base)
        body = dict(payload)
        body["model"] = model
        body["stream"] = bool(stream)
        data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "User-Agent": f"gretong-relay/{__version__}",
            PASSTHROUGH_HEADER: PASSTHROUGH_VALUE,
        }
        token = (cfg.fallback_token or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        timeout = float(cfg.fallback_timeout_s or 120.0)
        started = time.time()
        reason = "fallback_first" if exc is None else str(exc).replace("\n", " ")[:120]
        log(f"  fallback model={model} url={url} stream={stream} reason={reason}")
        if stream:
            try:
                resp = urllib.request.urlopen(request, timeout=timeout)
            except urllib.error.HTTPError as err:
                log(f"  fallback failed model={model} status={err.code}")
                try:
                    err.read(300)
                except Exception:
                    pass
                return False
            except Exception as err:
                log(f"  fallback failed model={model} error={str(err)[:120]}")
                return False
            committed = False
            try:
                # Peek at the stream before committing the relay's own 200:
                # the gateway reports stream failures as an SSE error event
                # with HTTP 200, which must not shadow the next fallback/direct.
                buffered = bytearray()
                ok = False
                peek_deadline = time.monotonic() + min(timeout, SSE_PEEK_SECONDS)

                def peek_timeout(seconds: float) -> None:
                    # urllib only exposes a per-read socket timeout; re-arm it
                    # with the remaining peek budget so a stalled stream cannot
                    # block for the full fallback timeout.
                    try:
                        sock = resp.fp.raw._sock
                    except Exception:
                        return
                    try:
                        sock.settimeout(max(0.05, seconds))
                    except Exception:
                        pass

                while True:
                    remaining = peek_deadline - time.monotonic()
                    if remaining <= 0:
                        log(f"  fallback failed model={model} stream error=peek timeout")
                        break
                    peek_timeout(remaining)
                    try:
                        line = resp.readline(65536)
                    except OSError:
                        log(f"  fallback failed model={model} stream error=peek timeout")
                        break
                    if not line:
                        break
                    buffered.extend(line)
                    if len(buffered) > MAX_SSE_PEEK_BYTES:
                        log(f"  fallback failed model={model} stream error=peek too large")
                        break
                    stripped = line.strip()
                    if not stripped or stripped.startswith(b":"):
                        continue
                    if not stripped.startswith(b"data:"):
                        # event:/id:/retry: headers, or a non-SSE JSON body.
                        continue
                    data_line = stripped[5:].strip()
                    if data_line == b"[DONE]":
                        break
                    try:
                        event = json.loads(data_line.decode("utf-8", "replace"))
                    except Exception:
                        # A single unterminated/oversized line is not a valid
                        # first event; keep peeking only while the byte budget
                        # above allows it.
                        if len(line) >= 65536 or not line.endswith(b"\n"):
                            continue
                        ok = True
                        break
                    if isinstance(event, dict) and event.get("error") and not event.get("choices"):
                        log(f"  fallback failed model={model} stream error={str(event.get('error'))[:120]}")
                        break
                    ok = True
                    break
                if not ok and len(buffered) <= MAX_SSE_PEEK_BYTES and time.monotonic() <= peek_deadline:
                    # A 200 with a plain JSON body (not SSE) is still usable.
                    try:
                        raw_text = bytes(buffered).decode("utf-8", "replace").strip()
                        obj = json.loads(raw_text) if raw_text else None
                    except Exception:
                        obj = None
                    if isinstance(obj, dict) and obj.get("choices") and not obj.get("error"):
                        ok = True
                    else:
                        log(f"  fallback failed model={model} stream error=empty or error event")
                        return False
                elif not ok:
                    return False
                # Restore the normal per-read timeout for the rest of the stream.
                peek_timeout(timeout)
                self.send_response(200)
                ctype = resp.headers.get("Content-Type") or "text/event-stream; charset=utf-8"
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                committed = True
                sent = 0
                if buffered:
                    self.wfile.write(bytes(buffered))
                    self.wfile.flush()
                    sent += len(buffered)
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    sent += len(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                log(f"  fallback ok model={model} stream=True took={round(time.time() - started, 2)}s bytes={sent}")
                return True
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                return True
            except Exception as err:
                if committed:
                    log(f"  fallback stream failed model={model} error={str(err)[:120]}")
                    return True
                log(f"  fallback failed model={model} error={str(err)[:120]}")
                return False
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as err:
            log(f"  fallback failed model={model} status={err.code}")
            try:
                err.read(300)
            except Exception:
                pass
            return False
        except Exception as err:
            log(f"  fallback failed model={model} error={str(err)[:120]}")
            return False
        try:
            out = json.loads(raw.decode("utf-8", "replace"))
            if not isinstance(out, dict) or ("error" in out and not out.get("choices")):
                log(f"  fallback returned invalid body model={model}")
                return False
        except Exception:
            log(f"  fallback returned invalid body model={model}")
            return False
        out.setdefault("model", model)
        log(f"  fallback ok model={model} stream=False took={round(time.time() - started, 2)}s")
        self._json(200, out)
        return True

    def _chat_json(self, model_id: str, payload: dict[str, Any], cfg: IiiConfig) -> None:
        started = time.time()
        completion = self.server.submit(
            self.server.runtime.engine.complete(model_id, payload, stream=False),
            timeout=float(cfg.timeout_s) + 30.0,
        )
        data = dict(completion.data or {})
        data["model"] = model_id
        if "id" not in data:
            data["id"] = "chatcmpl-" + os.urandom(12).hex()
        if "object" not in data:
            data["object"] = "chat.completion"
        log(f"  ok model={model_id} took={round(time.time() - started, 2)}s")
        self._json(200, data)

    def _chat_stream(self, model_id: str, payload: dict[str, Any], cfg: IiiConfig) -> None:
        started = time.time()
        completion = self.server.submit(
            self.server.runtime.engine.complete(model_id, payload, stream=True),
            timeout=float(cfg.timeout_s) + 30.0,
        )
        chunks = completion.chunks
        if chunks is None:
            raise IiiError("stream produced no chunks")

        future: "Any" = None
        sent = 0
        failed = False
        stop = threading.Event()
        pump_closed = threading.Event()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True

            items: "queue.Queue[tuple[str, Any]]" = queue.Queue(maxsize=STREAM_QUEUE_MAX)

            async def put_item(item: tuple[str, Any]) -> bool:
                # Non-blocking bounded put: never sleep the shared event loop.
                while not stop.is_set():
                    try:
                        items.put_nowait(item)
                        return True
                    except queue.Full:
                        await asyncio.sleep(0.05)
                return False

            async def pump() -> None:
                error: str | None = None
                try:
                    async for chunk in chunks:
                        if stop.is_set():
                            break
                        if not await put_item(("chunk", chunk)):
                            break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - defensive
                    error = str(exc)
                finally:
                    closer = getattr(chunks, "aclose", None)
                    if closer is not None:
                        try:
                            await closer()
                        except Exception:
                            pass
                    pump_closed.set()
                    if not stop.is_set():
                        await put_item(("error", error) if error else ("done", None))

            future = asyncio.run_coroutine_threadsafe(pump(), self.server.loop)
            try:
                while True:
                    try:
                        kind, value = items.get(timeout=0.25)
                    except queue.Empty:
                        # The pump enqueues its terminal marker before its
                        # future completes, so done+empty means all is drained.
                        if future.done() and items.empty():
                            break
                        continue
                    if kind == "chunk":
                        if value:
                            self.wfile.write(value)
                            self.wfile.flush()
                            sent += len(value)
                    elif kind == "done":
                        break
                    else:
                        failed = True
                        log(f"  stream error model={model_id}: {str(value)[:160]}")
                        # Tell the client the stream failed instead of ending
                        # cleanly as if the answer were complete.
                        error_chunk = {
                            "error": {
                                "message": str(value)[:300] or "upstream stream failed",
                                "type": "upstream_error",
                                "code": "RELAY_STREAM_FAILED",
                            }
                        }
                        try:
                            self.wfile.write(b"data: " + _compact(error_chunk) + b"\n\n")
                            self.wfile.flush()
                        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
                            pass
                        break
            finally:
                stop.set()
                if future is not None and not future.done():
                    future.cancel()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            raise
        finally:
            stop.set()
            if future is not None and not future.done():
                future.cancel()
            if future is not None:
                try:
                    future.result(timeout=4.0)
                except Exception:
                    pass
            if not pump_closed.is_set():
                # Headers failed before the pump started, or the pump was
                # cancelled before its first step: its ``finally`` never ran,
                # so close the upstream chunk iterator from this thread.
                closer = getattr(chunks, "aclose", None)
                if closer is not None:
                    try:
                        asyncio.run_coroutine_threadsafe(closer(), self.server.loop).result(timeout=2.0)
                    except Exception:
                        pass
        log(
            f"  {'failed' if failed else 'ok'} model={model_id} stream=True "
            f"took={round(time.time() - started, 2)}s bytes={sent}"
        )


# -------------------------------------------------------- 9Router DB sync
def default_9router_db(configured: str = "") -> Path | None:
    """Locate the 9Router sqlite database, including from a LocalSystem service."""
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    env = os.environ.get("NINEROUTER_DB", "").strip()
    if env:
        candidates.append(Path(env).expanduser())
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        candidates.append(Path(appdata) / "9router" / "db" / "data.sqlite")
    candidates.append(Path(r"C:\Users\USER\AppData\Roaming\9router\db\data.sqlite"))
    candidates.append(Path.home() / ".9router" / "db" / "data.sqlite")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0] if candidates else None


def _utc_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())


def current_combo_models(db_path: Path, combo_name: str = "iii") -> list[str] | None:
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None
    try:
        row = con.execute("SELECT models FROM combos WHERE name=?", (combo_name,)).fetchone()
        if not row:
            return None
        data = json.loads(row[0])
        return [str(x) for x in data] if isinstance(data, list) else None
    except Exception:
        return None
    finally:
        try:
            con.close()
        except Exception:
            pass


def sync_nine_router_combo(
    db_path: Path,
    model_ids: list[str],
    combo_name: str = "iii",
    prefix: str = "iii",
    default_model: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rewrite the 9Router combo to ``prefix/<id>`` after backing up the DB.

    Only the ``combos`` row and the matching provider connection's
    ``defaultModel`` are touched, inside one transaction.  A full sqlite
    backup is written next to the database before any change.
    """
    ids = [str(mid).strip() for mid in model_ids if str(mid).strip()]
    if not ids:
        raise ValueError("no model ids to sync")
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(f"9Router database not found: {db_path}")
    names = [f"{prefix}/{mid}" for mid in ids]
    now = _utc_stamp()
    con = sqlite3.connect(str(db_path), timeout=15)
    con.execute("PRAGMA busy_timeout=15000")
    try:
        # Read everything *inside* the write transaction: rows loaded before
        # BEGIN IMMEDIATE could be stale and their full JSON blobs would
        # overwrite concurrent edits made by the 9Router app.
        con.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
        row = con.execute("SELECT id, models FROM combos WHERE name=?", (combo_name,)).fetchone()
        if not row:
            con.rollback()
            raise ValueError(f"combo {combo_name!r} not found in {db_path}")
        try:
            old = json.loads(row[1])
            old_list = [str(x) for x in old] if isinstance(old, list) else []
        except Exception:
            old_list = []
        combo_changed = old_list != names
        conn_updates: list[tuple[str, dict[str, Any]]] = []
        if default_model:
            rows = con.execute("SELECT id, data FROM providerConnections").fetchall()
            for cid, raw in rows:
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                psd = data.get("providerSpecificData") if isinstance(data.get("providerSpecificData"), dict) else {}
                if str(psd.get("prefix") or data.get("prefix") or "") != prefix:
                    continue
                if data.get("defaultModel") == default_model:
                    continue
                data["defaultModel"] = default_model
                conn_updates.append((str(cid), data))
        result: dict[str, Any] = {
            "db": str(db_path),
            "combo": combo_name,
            "old": old_list,
            "new": names,
            "backup": "",
            "connections_updated": len(conn_updates),
            "changed": combo_changed or bool(conn_updates),
        }
        if dry_run or not result["changed"]:
            con.rollback()
            return result
        backup = Path(f"{db_path}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        suffix = 1
        while backup.exists():
            backup = Path(f"{db_path}.bak-{time.strftime('%Y%m%d-%H%M%S')}-{suffix}")
            suffix += 1
        # SQLite's backup API deadlocks if the source connection has an open
        # write transaction, so snapshot through a separate read-only
        # connection.  BEGIN IMMEDIATE still blocks other writers, giving a
        # consistent pre-change backup before any UPDATE runs.
        src = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
        try:
            bcon = sqlite3.connect(str(backup))
            try:
                src.backup(bcon)
            finally:
                bcon.close()
        finally:
            src.close()
        result["backup"] = str(backup)
        try:
            if combo_changed:
                con.execute(
                    "UPDATE combos SET models=?, updatedAt=? WHERE id=?",
                    (json.dumps(names, separators=(",", ":")), now, row[0]),
                )
            for cid, data in conn_updates:
                con.execute(
                    "UPDATE providerConnections SET data=?, updatedAt=? WHERE id=?",
                    (json.dumps(data, separators=(",", ":")), now, cid),
                )
            con.commit()
        except Exception:
            con.rollback()
            raise
        return result
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        con.close()


def fetch_relay_model_ids(url: str, timeout: float = 10.0, token: str = "") -> list[str]:
    """Fetch model ids from a running relay's ``/v1/models`` endpoint."""
    base = url.rstrip("/")
    if not base.endswith("/v1/models"):
        base = base + "/v1/models" if not base.endswith("/v1") else base + "/models"
    headers = {"User-Agent": f"gretong/{__version__}", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    items = data.get("data") if isinstance(data, dict) else data
    ids: list[str] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get("id"):
            mid = str(item["id"])
            for p in ("iii/", "opencode/", "oc/", "@grt/iii/"):
                if mid.startswith(p):
                    mid = mid[len(p):]
                    break
            if mid not in ids:
                ids.append(mid)
    return ids


# ------------------------------------------------------------------- process
def serve(
    host: str = "127.0.0.1",
    port: int = 30200,
    runtime: IiiRuntime | None = None,
    *,
    announce: bool = True,
) -> int:
    setup_file_logging()
    supervisor = None
    try:
        from .egress_supervisor import EgressSupervisor

        supervisor = EgressSupervisor(load_config=IiiConfig.load)
        try:
            supervisor.start()
        except Exception:
            pass
    except Exception:
        supervisor = None
    runtime = runtime or IiiRuntime()
    server = RelayServer((host, int(port)), runtime)
    server.start_loop()
    cfg = IiiConfig.load()
    if announce:
        auth = " auth=on" if (cfg.relay_token or "").strip() else " auth=off"
        log(
            f"gretong-iii-relay {__version__} on http://{host}:{int(port)}  "
            f"cli={cfg.cli}  exits={effective_exits(cfg)}  parallel={cfg.max_parallel}{auth}"
        )
        log(
            f"catalog: {len(runtime.catalog.models())} live model(s) "
            f"from {runtime.catalog.describe().get('source')}"
        )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        except Exception:
            pass
        server.stop_loop()
        if supervisor is not None:
            try:
                supervisor.stop()
            except Exception:
                pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gretong relay",
        description="Run gretong's dynamic OpenAI-compatible III relay.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("III_RELAY_PORT", "30200")),
        help="listen port (default: 30200 or III_RELAY_PORT)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("III_RELAY_HOST", "127.0.0.1"),
        help="bind address (default: 127.0.0.1)",
    )
    args = parser.parse_args(argv)
    try:
        return serve(args.host, args.port)
    except OSError as exc:
        print(f"gretong relay: cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
