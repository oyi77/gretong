"""HTTP gateway: OpenAI-compatible /v1 plus Anthropic /v1/messages."""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
import uuid
from typing import Any, AsyncIterator

from aiohttp import web

from . import __version__
from .catalog import Catalog, PREFIX
from .combos import ComboRouter, combo_public_name, find_combo
from .config import PASSTHROUGH_HEADER, PASSTHROUGH_VALUE, Config, diag_log
from .farmer import Farmer
from .iii import (
    IiiError,
    IiiRuntime,
    canonical_iii,
    classify_iii_error,
    is_iii_model,
)
from .upstream import Completion, Upstream, UpstreamError, build_payload
from .vault import Pool

ERROR_NOT_A_GRT = {
    "error": {
        "type": "invalid_request",
        "code": "GRT_NOT_A_GRT_MODEL",
        "message": "Only gretong models can be requested. Run 'gretong models' to list the available @grt/ names.",
    }
}
ERROR_NOT_ENABLED = {
    "error": {
        "type": "invalid_request",
        "code": "GRT_MODEL_NOT_ENABLED",
        "message": "the model exists but is not enabled in the panel; run 'gretong models' to see the enabled list.",
    }
}
ERROR_ALL_LANES = {
    "error": {
        "type": "upstream_unavailable",
        "code": "GRT_ALL_LANES_FAILED",
        "message": "The request could not be completed. All routes are temporarily unavailable. Please try again later.",
    }
}


def error_gone(model: str) -> dict[str, Any]:
    return {
        "error": {
            "type": "invalid_request",
            "code": "GRT_MODEL_GONE",
            "message": f"{model} is no longer available. Run 'gretong models' to see the current list.",
        }
    }


def _compact(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _text(status: int, text: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.Response(status=status, text=text, content_type="text/plain", charset="utf-8", headers=headers)


def _json_error(payload: dict[str, Any], status: int, headers: dict[str, str] | None = None) -> web.Response:
    # The binary serves JSON errors as text/plain bodies.
    return _text(status, _compact(payload), headers=headers)


def _retry_headers(retry_after_s: float | None) -> dict[str, str] | None:
    if retry_after_s is None:
        return None
    return {"Retry-After": str(max(1, int(math.ceil(float(retry_after_s)))))}


class GatewayError(Exception):
    def __init__(
        self, status: int, payload: dict[str, Any], retry_after_s: float | None = None
    ) -> None:
        super().__init__(payload)
        self.status = status
        self.payload = payload
        self.retry_after_s = retry_after_s


class Gateway:
    def __init__(self, config: Config | None = None, iii_runtime: IiiRuntime | None = None) -> None:
        self.base_config = config or Config.load()
        self.pool = Pool()
        self.catalog = Catalog()
        self.router = ComboRouter()
        self.upstream = Upstream(self.pool, self.catalog)
        self.farmer = Farmer(self.pool, self.catalog, self.base_config)
        self.iii = iii_runtime or IiiRuntime()
        self.started_at = time.time()
        self.farm_task: asyncio.Task[None] | None = None
        self._background: list[asyncio.Task[Any]] = []

    # ------------------------------------------------------------- helpers
    def config(self) -> Config:
        cfg = Config.load()
        return cfg

    def _resolve_names(self, model: str, cfg: Config) -> list[str]:
        """Validate ``model`` and return ordered upstream model names."""
        model = str(model or "").strip()
        if not model:
            raise GatewayError(400, {"_text": "missing model"})
        if not model.startswith(PREFIX):
            raise GatewayError(400, ERROR_NOT_A_GRT)
        combo = find_combo(cfg, model)
        if combo is not None:
            plan = self.router.plan(combo)
            return plan.models
        if is_iii_model(model):
            if not self.iii.enabled():
                raise GatewayError(404, error_gone(model))
            model_id = self.iii.catalog.resolve_id(model)
            if not model_id:
                raise GatewayError(404, error_gone(model))
            return [canonical_iii(model_id)]
        offers = self.catalog.load()
        if model not in offers:
            raise GatewayError(404, error_gone(model))
        enabled = set(cfg.models or [])
        if enabled and model not in enabled:
            raise GatewayError(400, ERROR_NOT_ENABLED)
        return [model]

    def _public_models(self, cfg: Config) -> list[str]:
        ids: list[str] = []
        for combo in cfg.combos:
            ids.append(combo_public_name(combo))
        offers = self.catalog.load()
        enabled = list(cfg.models) if cfg.models else list(offers.keys())
        for name in enabled:
            if name in offers and name not in ids:
                ids.append(name)
        if self.iii.enabled():
            for model in self.iii.catalog.models():
                name = canonical_iii(model.id)
                if name not in ids:
                    ids.append(name)
        return ids

    def _fallback_names(self, cfg: Config) -> list[str]:
        """Validated Workers AI / other non-III models used after III exhaustion."""
        offers = self.catalog.load()
        enabled = set(cfg.models or [])
        out: list[str] = []
        for raw in cfg.iii_fallback_models or []:
            name = str(raw or "").strip()
            if not name:
                continue
            if not name.startswith(PREFIX):
                name = PREFIX + name
            if is_iii_model(name) or name in out:
                continue
            if name not in offers:
                continue
            if enabled and name not in enabled:
                continue
            out.append(name)
        return out

    def _workers_fallbacks(self, cfg: Config) -> list[str]:
        """Validated III models tried in order when Workers AI fails."""
        if not self.iii.enabled():
            return []
        raw_names = list(cfg.workers_fallback_models or [])
        raw_names.extend(str(cfg.workers_fallback_model or "").replace("\n", ",").split(","))
        out: list[str] = []
        for raw in raw_names:
            name = str(raw or "").strip()
            if not name:
                continue
            if not is_iii_model(name):
                name = "iii/" + name
            model_id = self.iii.catalog.resolve_id(name)
            if not model_id:
                continue
            canonical = canonical_iii(model_id)
            if canonical not in out:
                out.append(canonical)
        return out

    def _workers_fallback(self, cfg: Config) -> str:
        """First validated III fallback (kept for backward compatibility)."""
        names = self._workers_fallbacks(cfg)
        return names[0] if names else ""

    async def execute(self, model: str, payload: dict[str, Any], stream: bool) -> Completion:
        cfg = self.config()
        names = self._resolve_names(model, cfg)
        if not names:
            raise GatewayError(503, ERROR_ALL_LANES)
        candidates = list(names)
        had_iii = any(is_iii_model(name) for name in names)
        if had_iii:
            for fallback in self._fallback_names(cfg):
                if fallback not in candidates:
                    candidates.append(fallback)
        else:
            # Reverse lane: Workers AI requests fall back to III model(s) when
            # the account pool is empty/cooling, so either lane can carry traffic.
            for workers_fallback in self._workers_fallbacks(cfg):
                if workers_fallback not in candidates:
                    candidates.append(workers_fallback)
        last: Exception | None = None
        last_workers: UpstreamError | None = None
        last_iii: IiiError | None = None
        for name in candidates:
            if is_iii_model(name):
                if not self.iii.enabled():
                    last = IiiError("the III engine is disabled")
                    continue
                model_id = self.iii.catalog.resolve_id(name)
                if not model_id:
                    last = IiiError(f"model {name} is not in the III catalog")
                    continue
                try:
                    result = await self.iii.engine.complete(canonical_iii(model_id), payload, stream=stream)
                    return result  # type: ignore[return-value]
                except IiiError as exc:
                    last = exc
                    last_iii = exc
                    continue
                except Exception as exc:  # never let one lane take the gateway down
                    last = exc
                    continue
            try:
                result = await self.upstream.complete(payload, [name], stream=stream)
                return result
            except UpstreamError as exc:
                last = exc
                last_workers = exc
                continue
        # Keep the III quota signal (429 + Retry-After) when the Workers lane
        # ends in a generic 503, so clients back off instead of seeing only
        # GRT_ALL_LANES_FAILED while the direct lane is cooling down.
        if isinstance(last, UpstreamError) and last.failure.status != 429 and last_iii is not None:
            iii_status, _code, _kind, _message, _retry_after = classify_iii_error(last_iii)
            if iii_status == 429:
                last = last_iii
        if isinstance(last, IiiError):
            status, code, kind, message, retry_after = classify_iii_error(last)
            # If the reverse Workers->III fallback failed without a limit but the
            # Workers lane itself was rate limited, keep its 429 + Retry-After.
            if status == 429 or last_workers is None or last_workers.failure.status != 429:
                raise GatewayError(
                    status,
                    {
                        "error": {
                            "type": kind,
                            "code": code,
                            "message": message,
                            "detail": str(last)[:500],
                        }
                    },
                    retry_after_s=retry_after,
                )
        if isinstance(last, UpstreamError) and last.failure.status == 429:
            last_workers = last
        if last_workers is not None and last_workers.failure.status == 429:
            failure = last_workers.failure
            raise GatewayError(
                429,
                {
                    "error": {
                        "type": "rate_limit_error",
                        "code": "rate_limit_exceeded",
                        "message": "the Workers AI pool is cooling down; retry after the upstream window",
                        "detail": str(last_workers)[:500],
                    }
                },
                retry_after_s=failure.park_seconds,
            )
        raise GatewayError(503, ERROR_ALL_LANES)

    # ------------------------------------------------------------- handlers
    async def handle_models(self, request: web.Request) -> web.Response:
        cfg = self.config()
        data = [{"id": mid, "object": "model", "owned_by": "gretong"} for mid in self._public_models(cfg)]
        return web.Response(text=_compact({"data": data, "object": "list"}), content_type="application/json")

    async def handle_root(self, request: web.Request) -> web.Response:
        return web.Response(status=404)

    async def _read_chat_body(self, request: web.Request) -> dict[str, Any] | web.Response:
        raw = await request.read()
        try:
            body = json.loads(raw)
        except Exception:
            return _text(400, "invalid JSON body")
        if not isinstance(body, dict):
            return _text(400, "invalid JSON body")
        return body

    @staticmethod
    def _is_passthrough(request: web.Request) -> bool:
        return request.headers.get(PASSTHROUGH_HEADER, "").strip().lower() == PASSTHROUGH_VALUE

    def _prepare_upstream_payload(
        self, body: dict[str, Any], cfg: Config, passthrough: bool = False,
    ) -> dict[str, Any]:
        if passthrough:
            # Context forwarded by the relay: keep the caller's messages intact.
            return build_payload(body)
        return build_payload(body, caveman=cfg.caveman, rtk=cfg.rtk, ponytail=cfg.ponytail)

    async def handle_chat(self, request: web.Request) -> web.StreamResponse:
        body = await self._read_chat_body(request)
        if isinstance(body, web.Response):
            return body
        model = body.get("model")
        if not isinstance(model, str) or not model.strip():
            return _text(400, "missing model")
        cfg = self.config()
        stream = bool(body.get("stream"))
        payload = self._prepare_upstream_payload(body, cfg, passthrough=self._is_passthrough(request))
        started = time.time()
        try:
            result = await self.execute(model, payload, stream=stream)
        except GatewayError as exc:
            status, data = exc.status, exc.payload
            headers = _retry_headers(exc.retry_after_s)
            if "_text" in data:
                diag_log("chat-error", status=status, latency_ms=int((time.time() - started) * 1000))
                return _text(status, str(data["_text"]), headers=headers)
            diag_log("chat-error", status=status, latency_ms=int((time.time() - started) * 1000), fp=_code_of(data))
            if stream:
                body = ("data: " + _compact(data) + "\n\n").encode("utf-8")
                resp_headers = {"Content-Type": "text/event-stream"}
                if headers:
                    resp_headers.update(headers)
                return web.Response(status=200, body=body, headers=resp_headers)
            return _json_error(data, status, headers=headers)

        diag_log("chat-ok", status=200, latency_ms=int((time.time() - started) * 1000))
        if stream and result.chunks is not None:
            chunks = result.chunks
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
            stream_error = ""
            try:
                await resp.prepare(request)
                try:
                    async for chunk in chunks:
                        await resp.write(chunk)
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    stream_error = f"{exc.__class__.__name__}: {exc}"
                if stream_error:
                    # A committed stream cannot change its status code, so
                    # surface the failure as an SSE error event instead of
                    # ending cleanly as if the answer were complete.
                    payload = {
                        "error": {
                            "type": "upstream_error",
                            "code": "UPSTREAM_STREAM_FAILED",
                            "message": stream_error[:300],
                        }
                    }
                    try:
                        await resp.write(("data: " + _compact(payload) + "\n\n").encode("utf-8"))
                    except Exception:
                        pass
                try:
                    await resp.write_eof()
                except Exception:
                    pass
            finally:
                await _close_stream(chunks)
            return resp
        return web.Response(text=_compact(result.data), content_type="application/json")

    # ------------------------------------------------------------ anthropic
    async def handle_messages(self, request: web.Request) -> web.StreamResponse:
        body = await self._read_chat_body(request)
        if isinstance(body, web.Response):
            return body
        model = body.get("model")
        if not isinstance(model, str) or not model.strip():
            return _text(400, "missing model")
        cfg = self.config()
        stream = bool(body.get("stream"))
        payload = anthropic_to_openai(body, cfg, passthrough=self._is_passthrough(request))
        started = time.time()
        try:
            result = await self.execute(model, payload, stream=stream)
        except GatewayError as exc:
            data = exc.payload
            headers = _retry_headers(exc.retry_after_s)
            if "_text" in data:
                return _text(exc.status, str(data["_text"]), headers=headers)
            err = anthropic_error(data)
            diag_log("messages-error", status=exc.status, latency_ms=int((time.time() - started) * 1000), fp=_code_of(data))
            if stream:
                resp_headers = {"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
                if headers:
                    resp_headers.update(headers)
                resp = web.StreamResponse(status=200, headers=resp_headers)
                await resp.prepare(request)
                await _sse(resp, "error", err)
                await resp.write_eof()
                return resp
            return web.Response(status=exc.status, text=_compact(err), content_type="application/json", headers=headers)
        diag_log("messages-ok", status=200, latency_ms=int((time.time() - started) * 1000))
        if stream:
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
            try:
                await resp.prepare(request)
                await self._stream_anthropic(resp, model, result)
                try:
                    await resp.write_eof()
                except Exception:
                    pass
            finally:
                if result.chunks is not None:
                    await _close_stream(result.chunks)
            return resp
        return web.Response(text=_compact(openai_to_anthropic(result.data or {}, model)), content_type="application/json")

    async def _stream_anthropic(self, resp: web.StreamResponse, model: str, result: Completion) -> None:
        message_id = "msg_" + uuid.uuid4().hex[:24]
        await _sse(resp, "message_start", {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })
        block_index = 0
        text_index: int | None = None
        text_closed = False
        had_block = False
        tool_blocks: dict[int, dict[str, Any]] = {}
        finish_reason = "end_turn"
        output_tokens = 0
        buffer = ""

        async def close_text() -> None:
            nonlocal text_closed
            if text_index is not None and not text_closed:
                text_closed = True
                await _sse(resp, "content_block_stop", {"type": "content_block_stop", "index": text_index})

        async def close_tools() -> None:
            for state in tool_blocks.values():
                if state.get("block_index") is not None and not state.get("closed"):
                    state["closed"] = True
                    await _sse(resp, "content_block_stop", {"type": "content_block_stop", "index": state["block_index"]})

        async def open_text() -> None:
            nonlocal block_index, text_index, had_block, text_closed
            if text_index is None:
                text_index = block_index
                block_index += 1
                had_block = True
                text_closed = False
                await _sse(resp, "content_block_start", {
                    "type": "content_block_start",
                    "index": text_index,
                    "content_block": {"type": "text", "text": ""},
                })

        async def emit_tool_delta(openai_index: int, call: dict[str, Any]) -> None:
            nonlocal block_index, had_block
            state = tool_blocks.get(openai_index)
            if state is None:
                state = {
                    "block_index": None, "id": "", "name": "", "pending": [], "closed": False,
                }
                tool_blocks[openai_index] = state
            if call.get("id"):
                state["id"] = str(call["id"])
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            if fn.get("name"):
                state["name"] = str(fn["name"])
            args = fn.get("arguments")
            piece = ""
            if isinstance(args, str):
                piece = args
            elif args is not None:
                try:
                    piece = json.dumps(args, separators=(",", ":"), ensure_ascii=False)
                except Exception:
                    piece = ""
            if state.get("block_index") is None and state.get("name"):
                await close_text()
                state["block_index"] = block_index
                block_index += 1
                had_block = True
                await _sse(resp, "content_block_start", {
                    "type": "content_block_start",
                    "index": state["block_index"],
                    "content_block": {
                        "type": "tool_use",
                        "id": state.get("id") or f"toolu_{uuid.uuid4().hex[:16]}",
                        "name": state["name"],
                        "input": {},
                    },
                })
                for pending in state["pending"]:
                    await _sse(resp, "content_block_delta", {
                        "type": "content_block_delta",
                        "index": state["block_index"],
                        "delta": {"type": "input_json_delta", "partial_json": pending},
                    })
                state["pending"] = []
            if piece:
                if state.get("block_index") is None:
                    state["pending"].append(piece)
                elif not state.get("closed"):
                    await _sse(resp, "content_block_delta", {
                        "type": "content_block_delta",
                        "index": state["block_index"],
                        "delta": {"type": "input_json_delta", "partial_json": piece},
                    })

        chunks_iter: AsyncIterator[bytes] = result.chunks or _empty_iter()
        stream_error: dict[str, Any] | None = None
        try:
            async for chunk in chunks_iter:
                buffer += chunk.decode("utf-8", "replace")
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_text = line[5:].strip()
                    if not data_text or data_text == "[DONE]":
                        continue
                    try:
                        event = json.loads(data_text)
                    except Exception:
                        continue
                    if isinstance(event, dict) and "error" in event:
                        stream_error = anthropic_error(event)
                        break
                    for choice in event.get("choices", []) if isinstance(event, dict) else []:
                        delta = choice.get("delta", {}) or {}
                        text = delta.get("content")
                        if isinstance(text, str) and text:
                            await open_text()
                            await _sse(resp, "content_block_delta", {
                                "type": "content_block_delta",
                                "index": text_index,
                                "delta": {"type": "text_delta", "text": text},
                            })
                        for call in delta.get("tool_calls") or []:
                            if not isinstance(call, dict):
                                continue
                            raw_index = call.get("index")
                            try:
                                tool_idx = int(raw_index) if raw_index is not None else len(tool_blocks)
                            except (TypeError, ValueError):
                                tool_idx = len(tool_blocks)
                            await emit_tool_delta(tool_idx, call)
                        if choice.get("finish_reason"):
                            finish_reason = map_stop_reason(str(choice["finish_reason"]))
                    usage = event.get("usage") if isinstance(event, dict) else None
                    if isinstance(usage, dict) and usage.get("completion_tokens"):
                        output_tokens = int(usage["completion_tokens"])
                if stream_error is not None:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            stream_error = {
                "type": "error",
                "error": {
                    "type": "api_error",
                    "message": f"upstream stream failed: {exc.__class__.__name__}: {str(exc)[:200]}",
                },
            }
        finally:
            await _close_stream(chunks_iter)
        if stream_error is not None:
            # Do not emit a normal message_delta/message_stop after a failed
            # stream: clients must see the error event, not a clean finish.
            await _sse(resp, "error", stream_error)
            await _sse(resp, "message_stop", {"type": "message_stop"})
            return
        await close_text()
        await close_tools()
        if not had_block:
            await open_text()
            await close_text()
        if tool_blocks and finish_reason == "end_turn":
            finish_reason = "tool_use"
        await _sse(resp, "message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": finish_reason, "stop_sequence": None},
            "usage": {"output_tokens": output_tokens},
        })
        await _sse(resp, "message_stop", {"type": "message_stop"})

    async def handle_health(self, request: web.Request) -> web.Response:
        info: dict[str, Any] = {"status": "ok", "version": __version__}
        errors: list[str] = []
        try:
            info["pool"] = self.pool.stats()
        except Exception as exc:
            info["pool"] = {"error": str(exc)[:200]}
            errors.append(f"pool: {str(exc)[:200]}")
        if self.iii.enabled():
            try:
                h = await self.iii.engine.health()
                info["iii"] = {
                    "enabled": True,
                    "cli": bool(h.get("cli_exists")),
                    "models": int((h.get("models") or {}).get("count") or 0),
                    "exits": [{"url": e.get("url"), "up": bool(e.get("up"))} for e in h.get("exits", [])],
                    "exit_pool": h.get("exit_pool", {}),
                    "identity": h.get("identity", {}),
                    "limit_retry": h.get("limit_retry", {}),
                    "double_layer_script": h.get("double_layer_script", ""),
                    "auto_egress": h.get("auto_egress", {}),
                    "ip_fallback": h.get("ip_fallback", {}),
                    "rotation": h.get("rotation", {}),
                    "stats": h.get("stats", {}),
                    "cooldowns": h.get("cooldowns", {}),
                }
            except Exception as exc:
                info["iii"] = {"enabled": True, "error": str(exc)[:200]}
                errors.append(f"iii: {str(exc)[:200]}")
        else:
            info["iii"] = {"enabled": False}
        if errors:
            info["status"] = "degraded"
            info["errors"] = errors
            return web.Response(status=503, text=_compact(info), content_type="application/json")
        return web.Response(text=_compact(info), content_type="application/json")

    # --------------------------------------------------------------- lifecycle
    async def on_startup(self, app: web.Application) -> None:
        self.pool.ensure_file()
        await self.iii.startup()
        # Supervise the farmer even when farming is disabled so enabling it in
        # config.json takes effect without restarting the gateway.
        self.farm_task = asyncio.create_task(self.farmer.run_forever(), name="gretong-farm")

    async def on_cleanup(self, app: web.Application) -> None:
        self.farmer.stop()
        if self.farm_task:
            self.farm_task.cancel()
            try:
                await self.farm_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.iii.shutdown()
        except Exception:
            pass


GATEWAY_KEY = web.AppKey("gateway", Gateway)


def create_app(config: Config | None = None, iii_runtime: IiiRuntime | None = None) -> web.Application:
    gateway = Gateway(config, iii_runtime)
    app = web.Application(client_max_size=32 * 1024 * 1024)
    app[GATEWAY_KEY] = gateway
    app.on_startup.append(gateway.on_startup)
    app.on_cleanup.append(gateway.on_cleanup)
    app.router.add_get("/", gateway.handle_root)
    app.router.add_get("/v1/models", gateway.handle_models)
    app.router.add_post("/v1/chat/completions", gateway.handle_chat)
    app.router.add_post("/v1/messages", gateway.handle_messages)
    app.router.add_get("/health", gateway.handle_health)
    return app


async def _empty_iter() -> AsyncIterator[bytes]:
    if False:
        yield b""


async def _close_stream(chunks: Any) -> None:
    closer = getattr(chunks, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:
        pass


async def _sse(resp: web.StreamResponse, event: str, data: dict[str, Any]) -> None:
    payload = f"event: {event}\ndata: {_compact(data)}\n\n"
    await resp.write(payload.encode("utf-8"))


def _code_of(payload: dict[str, Any]) -> str:
    try:
        return str(payload["error"]["code"])[:4]
    except Exception:
        return "0000"


# ----------------------------------------------------------- conversions
def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(parts)
    return ""


def _anthropic_image(block: dict[str, Any]) -> dict[str, Any] | None:
    source = block.get("source") or {}
    if source.get("type") == "base64" and source.get("data"):
        media = source.get("media_type") or "image/png"
        return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{source['data']}"}}
    if source.get("type") == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": source["url"]}}
    return None


def anthropic_to_openai(
    body: dict[str, Any], cfg: Config, passthrough: bool = False,
) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    system = body.get("system")
    if system:
        messages.append({"role": "system", "content": _content_to_text(system)})
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            messages.append({"role": role, "content": _content_to_text(content)})
            continue
        if role == "assistant":
            texts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(str(block.get("text") or ""))
                elif block.get("type") == "tool_use":
                    tool_calls.append({
                        "id": str(block.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                        "type": "function",
                        "function": {"name": str(block.get("name") or ""), "arguments": json.dumps(block.get("input") or {}, separators=(",", ":"))},
                    })
            out: dict[str, Any] = {"role": "assistant", "content": "\n".join(t for t in texts if t) or None}
            if tool_calls:
                out["tool_calls"] = tool_calls
            if out["content"] is None:
                out["content"] = ""
            messages.append(out)
        else:
            parts: list[dict[str, Any]] = []
            tool_results: list[dict[str, Any]] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    parts.append({"type": "text", "text": str(block.get("text") or "")})
                elif block.get("type") == "image":
                    img = _anthropic_image(block)
                    if img:
                        parts.append(img)
                elif block.get("type") == "tool_result":
                    tool_results.append({
                        "role": "tool",
                        "tool_call_id": str(block.get("tool_use_id") or ""),
                        "content": _content_to_text(block.get("content")),
                    })
            if tool_results:
                messages.extend(tool_results)
            if parts:
                if all(p.get("type") == "text" for p in parts):
                    messages.append({"role": "user", "content": "\n".join(p["text"] for p in parts)})
                else:
                    messages.append({"role": "user", "content": parts})
            elif not tool_results:
                messages.append({"role": "user", "content": ""})
    out_body: dict[str, Any] = {"messages": messages}
    if body.get("max_tokens") is not None:
        out_body["max_tokens"] = body["max_tokens"]
    for key in ("temperature", "top_p", "stream"):
        if key in body:
            out_body[key] = body[key]
    if body.get("stop_sequences"):
        out_body["stop"] = body["stop_sequences"]
    tools = []
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and tool.get("name"):
            tools.append({
                "type": "function",
                "function": {
                    "name": str(tool["name"]),
                    "description": str(tool.get("description") or ""),
                    "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                },
            })
    if tools:
        out_body["tools"] = tools
        choice = body.get("tool_choice")
        if isinstance(choice, dict):
            kind = choice.get("type")
            if kind == "any":
                out_body["tool_choice"] = "required"
            elif kind == "tool" and choice.get("name"):
                out_body["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
            elif kind == "none":
                out_body["tool_choice"] = "none"
    if passthrough:
        return build_payload(out_body)
    return build_payload(out_body, caveman=cfg.caveman, rtk=cfg.rtk, ponytail=cfg.ponytail)


def map_stop_reason(reason: str) -> str:
    return {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use", "content_filter": "end_turn"}.get(reason, "end_turn")


def openai_to_anthropic(data: dict[str, Any], model: str) -> dict[str, Any]:
    choice = (data.get("choices") or [{}])[0] if isinstance(data.get("choices"), list) else {}
    message = choice.get("message") or {}
    content: list[dict[str, Any]] = []
    text = message.get("content")
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        content.append({"type": "thinking", "thinking": reasoning})
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        args_raw = fn.get("arguments")
        try:
            args = json.loads(args_raw) if isinstance(args_raw, str) and args_raw else (args_raw if isinstance(args_raw, dict) else {})
        except Exception:
            args = {}
        content.append({"type": "tool_use", "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"), "name": str(fn.get("name") or ""), "input": args})
    if not content:
        content.append({"type": "text", "text": ""})
    usage = data.get("usage") or {}
    return {
        "id": "msg_" + str(data.get("id") or uuid.uuid4().hex)[:24].replace("-", ""),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": map_stop_reason(str(choice.get("finish_reason") or "stop")),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def anthropic_error(payload: dict[str, Any]) -> dict[str, Any]:
    err = payload.get("error") if isinstance(payload, dict) else {}
    if not isinstance(err, dict):
        err = {"message": str(err)}
    code = str(err.get("code") or "")
    if code == "GRT_ALL_LANES_FAILED":
        kind = "overloaded_error"
    elif code:
        kind = "invalid_request_error"
    else:
        kind = str(err.get("type") or "api_error")
    return {"type": "error", "error": {"type": kind, "message": str(err.get("message") or "request failed")}}


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``gretong serve`` (kept here for embedding)."""
    from .service import serve_forever

    return serve_forever(argv)
