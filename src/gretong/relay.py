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
import json
import os
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .config import Config
from .iii import IiiCatalog, IiiConfig, IiiEngine, IiiError, IiiRuntime
from .prompts import apply_to_messages

MAX_BODY = 32 * 1024 * 1024


def log(message: str) -> None:
    sys.stdout.write(f"[{time.strftime('%H:%M:%S')}] {message}\n")
    sys.stdout.flush()


def _compact(payload: Any) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def prepare_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Keep only what the III CLI needs, applying gretong prompt modes."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        messages = []
    try:
        cfg = Config.load()
        messages = apply_to_messages(
            messages, caveman=cfg.caveman, rtk=cfg.rtk, ponytail=cfg.ponytail
        )
    except Exception:
        pass
    if not messages:
        messages = [{"role": "user", "content": ""}]
    return {"messages": messages}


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
    low = detail.lower()
    limit_words = ("usage limit", "rate limit", "too many requests", "quota", "free usage")
    if any(word in low for word in limit_words):
        status, code, kind = 429, "rate_limit_exceeded", "rate_limit_error"
        message = "free usage limit reached or the upstream refused the request"
    elif "disabled" in low:
        status, code, kind = 503, "iii_disabled", "service_unavailable"
        message = "the III engine is disabled"
    elif "not in the iii catalog" in low or "no exit route" in low or "cooling down" in low:
        status, code, kind = 503, "iii_unavailable", "service_unavailable"
        message = "the III upstream is temporarily unavailable"
    else:
        status, code, kind = 503, "iii_unavailable", "upstream_error"
        message = "the III upstream refused the request"
    return status, {
        "error": {
            "message": message,
            "type": kind,
            "code": code,
            "detail": detail[:500],
        }
    }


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
        self.started_at = time.time()
        self._refresh_future: Any = None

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

    def stop_loop(self) -> None:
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
        return future.result(timeout=timeout)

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
    def _json(self, code: int, payload: Any) -> None:
        data = _compact(payload)
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass

    def _not_found(self) -> None:
        self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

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
            health = srv.submit(srv.runtime.engine.health(), timeout=12.0)
            exits = [{"url": e.get("url"), "up": bool(e.get("up"))} for e in health.get("exits", [])]
            payload = {
                "ok": True,
                "service": "gretong-iii-relay",
                "version": __version__,
                "cli": bool(health.get("cli_exists")),
                "exits": exits,
                "models": int(health.get("models", {}).get("count") or 0),
                "catalog": health.get("models", {}),
                "stats": health.get("stats", {}),
                "cooldowns": health.get("cooldowns", {}),
                "direct_available": health.get("direct_available", True),
                "max_parallel": health.get("max_parallel"),
                "uptime_s": round(time.time() - srv.started_at, 1),
            }
        except Exception as exc:
            cfg = IiiConfig.load()
            payload = {
                "ok": False,
                "service": "gretong-iii-relay",
                "version": __version__,
                "cli": cfg.cli_exists,
                "exits": [],
                "models": len(srv.runtime.catalog.models()),
                "error": str(exc)[:300],
            }
        self._json(200, payload)

    # ----------------------------------------------------------------- POST
    def _read_body(self) -> bytes | None:
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            length = 0
        if length > MAX_BODY:
            self._json(413, {"error": {"message": "request body too large", "type": "invalid_request_error"}})
            return None
        if length > 0:
            return self.rfile.read(length)
        if str(self.headers.get("Transfer-Encoding", "")).lower() == "chunked":
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                size_text = line.split(b";", 1)[0]
                try:
                    size = int(size_text, 16)
                except ValueError:
                    break
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > MAX_BODY:
                    self._json(413, {"error": {"message": "request body too large", "type": "invalid_request_error"}})
                    return None
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        return b"{}"

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/")
        # NineRouter and other clients build the path from the provider
        # transport, so accept any path ending in chat/completions.
        if not path.endswith("chat/completions"):
            self._not_found()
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
        if not srv.runtime.catalog.models():
            self._json(503, {"error": {"message": "no III models are available", "type": "service_unavailable", "code": "iii_no_models"}})
            return
        model_id, mapping = resolve_relay_model(srv.runtime.catalog, cfg, requested)
        if not model_id:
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
        log(f"chat model={requested!r} -> {model_id} ({mapping}) stream={stream}")
        try:
            if stream:
                self._chat_stream(model_id, payload, cfg)
            else:
                self._chat_json(model_id, payload, cfg)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            return
        except Exception as exc:  # pragma: no cover - defensive
            status, err = error_payload(exc)
            self._json(status, err)

    def _complete_error(self, exc: Exception, model_id: str) -> None:
        status, payload = error_payload(exc)
        log(f"  failed model={model_id} status={status} detail={str(exc)[:160]}")
        self._json(status, payload)

    def _chat_json(self, model_id: str, payload: dict[str, Any], cfg: IiiConfig) -> None:
        started = time.time()
        try:
            completion = self.server.submit(
                self.server.runtime.engine.complete(model_id, payload, stream=False),
                timeout=float(cfg.timeout_s) + 30.0,
            )
        except IiiError as exc:
            self._complete_error(exc, model_id)
            return
        except Exception as exc:
            self._complete_error(exc, model_id)
            return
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
        try:
            completion = self.server.submit(
                self.server.runtime.engine.complete(model_id, payload, stream=True),
                timeout=float(cfg.timeout_s) + 30.0,
            )
        except IiiError as exc:
            self._complete_error(exc, model_id)
            return
        except Exception as exc:
            self._complete_error(exc, model_id)
            return
        chunks = completion.chunks
        if chunks is None:
            self._complete_error(IiiError("stream produced no chunks"), model_id)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        items: "queue.Queue[tuple[str, Any]]" = queue.Queue()

        async def pump() -> None:
            try:
                async for chunk in chunks:
                    items.put(("chunk", chunk))
                items.put(("done", None))
            except Exception as exc:  # pragma: no cover - defensive
                items.put(("error", str(exc)))

        future = asyncio.run_coroutine_threadsafe(pump(), self.server.loop)
        sent = 0
        try:
            while True:
                kind, value = items.get()
                if kind == "chunk":
                    if value:
                        self.wfile.write(value)
                        self.wfile.flush()
                        sent += len(value)
                elif kind == "done":
                    break
                else:
                    log(f"  stream error model={model_id}: {str(value)[:160]}")
                    break
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            future.cancel()
            raise
        finally:
            if not future.done():
                future.cancel()
        log(f"  ok model={model_id} stream=True took={round(time.time() - started, 2)}s bytes={sent}")


# ------------------------------------------------------------------- process
def serve(
    host: str = "127.0.0.1",
    port: int = 30200,
    runtime: IiiRuntime | None = None,
    *,
    announce: bool = True,
) -> int:
    runtime = runtime or IiiRuntime()
    server = RelayServer((host, int(port)), runtime)
    server.start_loop()
    cfg = IiiConfig.load()
    if announce:
        log(
            f"gretong-iii-relay {__version__} on http://{host}:{int(port)}  "
            f"cli={cfg.cli}  exits={cfg.exits}  parallel={cfg.max_parallel}"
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
