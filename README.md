# gretong

Local OpenAI- and Anthropic-compatible gateway for free-tier Workers AI models and
free opencode.ai models (`@grt/iii/...`), with a dynamic catalog, encrypted account
pool, auto-farming, zero-config egress management, and a standalone relay for 9Router.

## Demo

[![gretong demo — silent 37-second autoplay preview; click to open the video with sound](docs/demo/gretong-demo-autoplay.gif)](docs/demo/gretong-demo.mp4)

Silent autoplay preview of the full 37-second film (loops; mute-friendly). Click it
for **[gretong-demo.mp4](docs/demo/gretong-demo.mp4)** with the original score and
sound design — install, start, send an OpenAI-compatible request, run the relay,
and stop. [Poster](docs/demo/poster.png) · [source, storyboard and rebuild steps](docs/demo/).

> GitHub strips `autoplay`/`loop` from Markdown video tags, so the README embeds a
> GIF rendered from the film to autoplay inline; the MP4 link carries the audio.

## Install

### Windows standalone binary (no Python needed)

```powershell
irm https://github.com/oyi77/gretong/releases/latest/download/gretong-windows-x64.exe -OutFile gretong.exe
.\gretong.exe --version
```

The executable is the full CLI (`start`, `stop`, `status`, `serve`, `relay`, `iii`, ...).
The [releases page](https://github.com/oyi77/gretong/releases/latest) also carries the
Python wheel and source archive.

### Remote one-line installers (Python package)

Windows PowerShell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/oyi77/gretong/main/install.ps1 | iex"
```

Linux / macOS:

```sh
curl -fsSL https://raw.githubusercontent.com/oyi77/gretong/main/install.sh | sh
```

Both installers need Python 3.10+, `pip` and `git`; they also work from a local
checkout or copied file. `install.ps1` additionally refreshes the optional WARP
helper scripts in `%GRETONG_HOME%\warp`.

### Manual install

```bash
pip install "git+https://github.com/oyi77/gretong.git"
# or from a checkout:
pip install -e .
```

Both `gretong` and `gretong-py` console scripts run this Python implementation.
On Windows, if an older Rust `gretong.exe` shadows them on `PATH`, use `gretong-py`
or `py -3.12 -m gretong`.

## Quick start

```powershell
gretong start                 # start gateway on http://127.0.0.1:20218
gretong status                # running / not running + API URL
gretong models                # list @grt/... models and combos
```

Send an OpenAI-compatible request:

```powershell
$body = '{"model":"@grt/iii/big-pickle","messages":[{"role":"user","content":"Say OK"}]}'
Invoke-RestMethod http://127.0.0.1:20218/v1/chat/completions `
  -Method Post -ContentType 'application/json' -Body $body
```

```bash
curl http://127.0.0.1:20218/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"@grt/iii/big-pickle","messages":[{"role":"user","content":"Say OK"}]}'
```

Example response body (trimmed):

```json
{
  "object": "chat.completion",
  "model": "@grt/iii/big-pickle",
  "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]
}
```

Optional standalone relay for 9Router / other OpenAI clients:

```powershell
gretong relay start --port 30200
gretong relay status
gretong relay stop
gretong stop
```

The gateway also serves `GET /health`, `GET /v1/models`, Anthropic-compatible
`POST /v1/messages`, SSE streaming, and combo models.

## What it does

- **Two free-model lanes in one API:** Workers AI (`@grt/<model>`) and opencode.ai
  III models (`@grt/iii/<id>`), plus rotating/sticky combos.
- **Explicit III stays on III:** `@grt/iii/...` requests force the III engine and skip
  Workers-first fallback; bare models still follow normal fallback rules.
- **Resilient III engine:** stateless HTTP inference by default, dynamic catalog,
  pooled HTTP/SOCKS5 exits, WARP/Tor/usque auto-egress, hedged first round,
  quota-aware shared circuit breaker, and per-IP last-resort providers.
- **Account pool and farmer:** AES-256-GCM encrypted pool with health tracking and
  background account provisioning.
- **Standalone relay:** stdlib-only OpenAI-compatible relay (`gretong relay`) with
  optional bearer-token auth, usable locally or on a LAN.
- **Easy distribution:** one-line installers, wheel/sdist, and a standalone Windows exe.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/III.md](docs/III.md) | III engine transports, routing, exits, rotation, breaker, parameter support |
| [docs/RELAY.md](docs/RELAY.md) | Standalone relay, 9Router setup, tokens, fallback ordering |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Files, store layout, `iii.json`, environment variables |
| [docs/REFERENCE.md](docs/REFERENCE.md) | Architecture, farmer, full CLI list, HTTP API, prompt modes, vault, dev notes |
| [docs/demo/](docs/demo/) | Demo film, storyboard/script, editable Canvas source |

## Notes

- Package installs need Python 3.10+; the Windows executable needs nothing else.
- Rotation, WARP/Tor/usque healing, and last-resort providers are automatic and
  best-effort. No tool can clear a quota bucket that is exhausted on every exit at
  once; the breaker then waits for the shortest cooldown and fails fast with `429`.
- Farmed accounts and automated free-tier usage may violate upstream terms of
  service. See [docs/REFERENCE.md](docs/REFERENCE.md#disclaimer) and `LICENSE` (MIT).
- Credits: original binary and installer by
  [TkgJamuKeliling/gretong](https://github.com/TkgJamuKeliling/gretong) (MIT);
  reimplementation at [oyi77/gretong](https://github.com/oyi77/gretong).
