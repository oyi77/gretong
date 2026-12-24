# gretong

Local OpenAI- and Anthropic-compatible gateway for free-tier Workers AI models
and free opencode.ai models driven through the III CLI, with a dynamic model
catalog, an encrypted account pool and an automated account farmer.

This repository is a **clean-room Python reimplementation** of the
closed-source `gretong` v1.0.3 binary originally published at
[TkgJamuKeliling/gretong](https://github.com/TkgJamuKeliling/gretong).  It was
rebuilt from the binary's observable behaviour, its CLI output, HTTP error
contracts, strings and on-disk store formats.  No original source code was
available or used.

> **Why Python?**  The original is a Rust binary.  The reimplementation keeps
> the same CLI, HTTP contract, store layout and farming pipeline in pure Python
> so it can be audited, modified and run anywhere Python 3.10+ is available.

## How it works

```
            ┌────────────────────────────────────────────────────┐
 OpenAI ───▶│  gretong :20218                                    │
 clients    │   GET  /v1/models                                  │
 Anthropic ─│   POST /v1/chat/completions   (stream or JSON)     │
 clients    │   POST /v1/messages           (stream or JSON)     │
            └───────────────┬────────────────────────────────────┘
                            │ resolves @grt/<model> or @grt/<combo>
                            ▼
            ┌────────────────────────────────────────────────────┐
            │  catalog (store/catalog.json) + combos             │
            └───────────────┬────────────────────────────────────┘
                            ▼
            ┌────────────────────────────────────────────────────┐
            │  account pool (store/pool.enc, AES-256-GCM)        │
            │   least-used healthy account, cooldown on 429,     │
            │   burned on 401/403                                │
            └───────────────┬────────────────────────────────────┘
                            ▼
     Workers AI OpenAI-compatible endpoint (Cloudflare)
       {base}/accounts/{account_id}/ai/v1/chat/completions
```

The gateway also exposes the **III engine** (`src/gretong/iii.py`), which drives
the bundled `opencode-cli.exe` for free opencode.ai models as
`@grt/iii/<id>` — right next to Workers AI models and inside the same combos:

```
  @grt/iii/<id> ──▶ III engine (async)
                      │  dynamic catalog (store/iii-models.json)
                      │  direct first, then Psiphon exits round-robin
                      │  per-route cooldowns + TCP liveness probes
                      ▼
                opencode-cli.exe run --standalone --format json
                  --model opencode/<id> --auto     (per request)
```

The same engine powers a standalone OpenAI-compatible relay
(`gretong relay --port 30200`), a drop-in replacement for the old static
`C:\opencode\relay.py` used by 9Router.

The **farmer** (`src/gretong/farmer.py`) runs in the background while the
gateway is up and the pool has fewer healthy accounts than the target (4):

1. Probe an exit route (`https://api6.ipify.org`) from `GRETONG_PROXIES`,
   `proxies.txt`, WARP wireproxy slots or direct.
2. Open a disposable mailbox (fmail.men, mail.tm, mail.gw, guerrillamail,
   optional `/api/v1` temp-mail provider).
3. Launch Chrome/Edge/Brave headless (`--remote-debugging-port=0`) with a
   per-slot profile and drive the Cloudflare dashboard sign-up page over CDP.
4. Submit the form, wait for the confirmation e-mail, enter the code, then
   create an API token with the **Workers AI Read/Write** permission groups
   from the logged-in page.
5. Confirm the new token answers `say ok` on a free model and store the
   account in the encrypted pool.

Every step emits `evt-farm-*` diagnostic lines and never crashes the gateway.
Failure classes (`Network`, `Unknown`), reasons (``no exit route answered a
probe`, `verification was refused`, `no confirmation mail arrived`, ...),
domain cooldowns and burned routes/networks mirror the original binary.

## Install

Requirements: Python 3.10+, `pip`.

```bash
pip install "git+https://github.com/oyi77/gretong.git"
# or from a checkout
pip install .
```

One-line installers live in the repo root:

* Windows: `install.cmd` (calls `install.ps1`)
* Linux / macOS: `./install.sh`

Optional SOCKS5 support for WARP routes: `pip install "gretong[socks]"`.

## Usage

```
gretong                    start the service (if needed) and open the panel
gretong start [--port N]   start the background service
gretong stop               stop the background service
gretong status             show whether the service is running
gretong models             list available @grt/ models and combos
gretong models refresh     refresh the catalog from the upstream feed
gretong combo              list combos
gretong combo add NAME MODEL...   create a combo
gretong combo set NAME MODEL...   replace a combo's model list
gretong combo rm NAME      remove a combo
gretong doctor             check port, catalog, pool and routes
gretong panel              show the status panel (refreshes in a terminal)
gretong update [--check]   check for / explain how to install a newer release
gretong pool list          list accounts in the encrypted pool
gretong pool add --token cfut_... --account-id <id> [--email ...]
gretong pool rm ACCOUNT_ID
gretong pool refresh       refresh the model catalog using a pooled account
gretong farm [once]        run one farming round in the foreground
gretong iii [status]       show III engine, catalog, exits, cooldowns and stats
gretong iii models [--refresh]   list live III models (dynamic catalog)
gretong iii refresh        refresh the III catalog from opencode.ai + CLI
gretong iii test [MODEL] [--proxy URL]   run a tiny "say ok" request
gretong iii on|off|config  enable/disable or print III configuration
gretong iii set KEY VALUE  update a setting in store/iii.json
gretong relay [--port N]   run the standalone OpenAI-compatible III relay
gretong relay start [--port N] | stop | status   manage it in the background
```

### III free-model engine

* **Dynamic catalog.** `store/iii-models.json` is fetched from
  `https://opencode.ai/inference/openai/v1/models` (chat models with zero text
  price exposing `chat-completions` or `responses`) and intersected with the
  models the installed CLI advertises (`opencode-cli.exe --standalone models`).
  Nothing is hard-coded: the builtin list is only an offline fallback.  The
  catalog refreshes on start, when stale (`III_MODELS_TTL`, default 1800 s) and
  from the background refresh loop every 60 s.
* **Naming.** Public names are `@grt/iii/<id>` in `/v1/models`.  Requests also
  accept `@grt/iii`, `iii/<id>`, `opencode/<id>`, `oc/<id>` and bare ids;
  `#tag` suffixes are ignored.  The default model is
  `deepseek-v4.1-flash-free` (then `mimo-v2.6-flash-free`, `big-pickle`,
  `iceman-free`, otherwise the first live model); override it with
  `gretong iii set default_model <id>`.
* **Routing.** Every request tries direct first, then the configured exits in
  round-robin (`http://127.0.0.1:8123`, `http://127.0.0.1:8125` by default),
  skipping routes that are cooling down or fail a quick TCP probe.  A failed
  attempt fails over to the next route; rate-limit errors cool the route down
  for 300 s, other failures use `direct_cooldown_s` / `exit_cooldown_s`.
  `III_MAX_PARALLEL` bounds concurrent CLI runs.
* **Gateway integration.** `GET /v1/models` lists the live `@grt/iii/<id>`
  models, `POST /v1/chat/completions` (stream and JSON) and
  `POST /v1/messages` work, combos can mix Workers AI and III members, and
  `GET /health` includes an `iii` section (CLI, model count, exits, stats,
  cooldowns).  Unknown `@grt/iii/...` names answer `404 GRT_MODEL_GONE`.

#### Standalone relay (9Router)

`gretong relay --port 30200` (or `python -m gretong relay`) serves the same
engine without the gateway.  It uses only the Python standard library, so it
runs under any Python 3.10+:

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/v1/models` | live catalog (`id`, `owned_by: "opencode"`, limits, capabilities) |
| POST | `/v1/chat/completions` | OpenAI chat completions, stream SSE or JSON; any path ending in `chat/completions` is accepted |
| GET | `/health` | relay, CLI, exits, model count and stats |

Existing clients that still send stale model names (for example
`minimax-m3.1-flash-free` or `deepseek-v4.1-flash-1214-free`) are mapped to the
closest live model, or to the default model; set `III_STRICT_MODELS=1` to
answer `404` instead.  That keeps the 9Router combo `iii` working even though
its stored model list predates the current catalog.  Upstream rate limits keep
the legacy contract: HTTP 429
`{"error":{"message":"free usage limit reached or the upstream refused the request","type":"rate_limit_error","code":"rate_limit_exceeded",...}}`.

`C:\opencode\relay.py` is now a thin launcher for this module: the service
command (`python C:\opencode\relay.py --port 30200`) and the `III_CLI`,
`III_PROFILE`, `III_WORK` layout next to the CLI are unchanged.  The launcher
reuses `~/.gretong` (so the CLI and relay share `store/iii.json` and the model
cache) and falls back to `C:\opencode\gretong-home` when that directory is not
writable for the service account.  Restart the relay service once (as
administrator) to replace the running legacy process.

### Combo rotation

`gretong combo add mix @grt/qwen3.8-27b @grt/gemma-4-26b-a4b-it --sticky 2`

A combo is exposed as `@grt/<name>` in `/v1/models`.  With `rotate` on
(default) each model takes `sticky` consecutive requests before the next one;
`--no-rotate` always starts from the first model.  If a model fails, the
request falls through to the next model in the combo and then to another
pooled account.  If everything fails the gateway answers

* non-stream: `503` with `GRT_ALL_LANES_FAILED`
* stream: `200 text/event-stream` with a single `data: {"error": ...}` event

### HTTP API

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/v1/models` | lists `@grt/<combo>` and enabled catalog models |
| POST | `/v1/chat/completions` | OpenAI chat completions, `stream` supported |
| POST | `/v1/messages` | Anthropic Messages API, `stream` supported |

Error contract (same as v1.0.3, JSON bodies are served as `text/plain`):

| HTTP | code | when |
| --- | --- | --- |
| 400 | `GRT_NOT_A_GRT_MODEL` | model name does not start with `@grt/` |
| 404 | `GRT_MODEL_GONE` | `@grt/...` is not a combo and not in the catalog |
| 400 | `GRT_MODEL_NOT_ENABLED` | model exists in the catalog but not in `models` |
| 503 | `GRT_ALL_LANES_FAILED` | every model/account/route failed |
| 400 | plain text `invalid JSON body` / `missing model` | malformed request |

`/v1/messages` maps the same failures to Anthropic error envelopes.

### Prompt modes

`caveman`, `rtk` and `ponytail` in `store/config.json` activate prompt
directives (`off`, `lite`, `full`, `ultra`; `rtk` is boolean).  The directive
is appended to the system message or inserted as a new system message before
the request goes upstream.

## Configuration and files

Home defaults to `~/.gretong`; override with `GRETONG_HOME`.

```
~/.gretong/
├── gretong.pid            background service pid
├── update.json            {"latest":"1.0.3"} release cache
├── proxies.txt            one proxy URL per line (http:// or socks5://)
├── rotate.ps1 / rotate.sh optional WARP rotation script
├── warp/                  wireproxy *.conf SOCKS5 slots
├── browser/slot-N/        per-slot Chromium profiles
├── store/
│   ├── config.json        port, farming_enabled, prompt modes, models, combos
│   ├── catalog.json       {"@grt/<name>": {"slot": 1, "raw": "@cf/..."}}
│   ├── slots.json         four hex slot ids
│   ├── key.bin            32-byte pool key (local only)
│   ├── pool.enc           encrypted account pool (AES-256-GCM)
│   ├── mail-<slot>.json   refused_at / domains / cooled / quarantined
│   ├── iii.json           III engine settings (enabled, exits, cooldowns, ...)
│   ├── iii-models.json    cached dynamic III model catalog
│   ├── relay.pid / relay.json  background `gretong relay` process
│   └── burned.json        routes / networks / observed exit IPs
└── logs/
    ├── serve.out          service stdout + evt-farm-* lines
    └── diag-YYYY-MM-DD.log  request diagnostics (redacted)
```

`store/config.json` default:

```json
{"port":20218,"farming_enabled":true,"caveman":"off","rtk":false,"ponytail":"off","models":[],"combos":[]}
```

### Environment

| Variable | Purpose |
| --- | --- |
| `GRETONG_HOME` | home directory (default `~/.gretong`) |
| `GRETONG_PROXIES` | comma-separated proxy URLs for farming (first priority) |
| `GRETONG_BROWSER` | path to chrome / msedge / brave / chromium |
| `GRETONG_UA_VANILLA` | if set, use a regular Chrome UA string |
| `GRETONG_ROTATE_SCRIPT` | script run when all exit routes are cooling |
| `GRETONG_UPSTREAM_BASE` | override `https://api.cloudflare.com/client/v4` |
| `GRETONG_FARM_TARGET` | healthy accounts to keep (default `4`) |
| `GRETONG_FARM_LIMIT_WAIT` | backoff seconds after limit/refusal (default `120`) |
| `GRETONG_SIGNUP_TIMEOUT` | seconds to wait for the sign-up form (default `90`) |
| `GRETONG_MAIL_TIMEOUT` | seconds to wait for confirmation mail (default `120`) |
| `GRETONG_TEMPAPI_BASE` | base URL of a `/api/v1` temp-mail provider |
| `GRETONG_SIGNUP_URL` | override sign-up URL (default `https://dash.cloudflare.com/sign-up`) |
| `III_CLI` | path to the III / opencode CLI (default `C:\opencode\opencode-cli.exe` or `opencode-cli` on PATH) |
| `III_PROFILE`, `III_WORK` | profile and working directory passed to the CLI |
| `III_EXITS` | comma-separated exit proxy URLs (default `http://127.0.0.1:8123,http://127.0.0.1:8125`) |
| `III_TIMEOUT` | per-attempt timeout in seconds (default `900`) |
| `III_MAX_PARALLEL` | concurrent CLI attempts (default `4`) |
| `III_MODELS_URL` | model feed for the dynamic catalog |
| `III_MODELS_TTL` | catalog freshness in seconds (default `1800`) |
| `III_DIRECT_FIRST` | set `0` to try exits before direct |
| `III_VERIFY_CLI_MODELS` | set `0` to skip intersecting with the CLI model list |
| `III_STRICT_MODELS` | set `1` to reject unknown/stale model names instead of falling back |
| `III_DISABLED` | set `1` to disable the III engine completely |
| `III_RELAY_PORT`, `III_RELAY_HOST` | defaults for `gretong relay` (default `30200`, `127.0.0.1`) |

Settings in `store/iii.json` (written by `gretong iii set KEY VALUE`):
`enabled`, `cli`, `profile`, `work`, `exits`, `timeout_s`, `max_parallel`,
`direct_first`, `direct_cooldown_s`, `exit_cooldown_s`, `models_url`,
`models_ttl_s`, `verify_cli_models`, `cli_probe_timeout_s`, `default_model`,
`pinned_models`, `exclude_models`, `strict_models`.  Environment variables win
over the file.

## Vault format

`store/pool.enc` written by this implementation:

```
"GRT2" || nonce(12 bytes) || AES-256-GCM(JSON account list, AAD="gretong-pool-v2")
```

using the 32-byte key in `store/key.bin`.  A `pool.enc` from another
implementation (for example the original binary's vault) cannot be read; it is
left untouched and renamed to `pool.enc.legacy-<timestamp>` on first load so
nothing is silently overwritten.  Use `gretong pool add` to populate the pool
manually.

Account object:

```json
{"id":"…","email":"…","password":"…","api_token":"cfut_…","account_id":"…",
 "added_at":0,"last_used_at":null,"uses":0,"state":"healthy","until":null,
 "last_error":null,"source":"farm"}
```

## Reverse-engineering notes

What was recovered from the v1.0.3 binary and reproduced here:

* CLI commands, messages and the default `config.json`/`catalog.json`/
  `slots.json` layout; `~/.gretong` home, `GRETONG_*` environment variables.
* HTTP contract: `GET /v1/models`, `POST /v1/chat/completions`,
  `POST /v1/messages`, exact error codes/messages and status codes.
* Model naming: `@cf/<vendor>/<model>` upstream, `@grt/<short>` public,
  combos as `@grt/<combo>`; combos carry `rotate` + `sticky`.
* Prompt compression modes (`caveman`, `rtk`, `ponytail`).
* Farming pipeline: 4 slots, multi-lane temp mail (`/api/v1/*`, mail.tm,
  `/v1/random`, guerrillamail ajax), CDP browser driving
  `dash.cloudflare.com` sign-up with an injected `fetch`/XHR hook for
  `/api/v4/user*` and `/profile/api-tokens`, WARP wireproxy SOCKS5 slots,
  `api6.ipify.org` exit probes, burn store, per-slot mail store, `evt-farm-*`
  diagnostics.
* Upstream inference paths `/accounts/{id}/ai/v1/chat/completions` and
  `/public/inference/openai/v1/models` (the original assembles parts of the
  host dynamically; this implementation uses Cloudflare's documented
  endpoints, overridable via `GRETONG_UPSTREAM_BASE`).

Known differences / limits:

* The legacy `pool.enc` format is not decrypted (unknown KDF/AEAD layout);
  it is preserved under a `.legacy-*` name and a fresh vault is used.
* The browser sign-up flow is best-effort against a live anti-bot page and
  Turnstile.  Success depends on the exit route, the mailbox domain and
  Cloudflare's current sign-up UI.  The closed-source binary behaves the same
  way; this repo does not bundle any bypass, solver or bypass credential.
* `update` prints the upgrade instructions instead of swapping the running
  binary in place.
* The original TUI is replaced by a lightweight status panel.

## Disclaimer

This project is provided for research and interoperability purposes.  It
automates creation of free-tier accounts and token usage; doing so may violate
the upstream provider's terms of service and can result in account or network
bans.  You are responsible for how you use it.  No warranty is given; see
`LICENSE` (MIT).

## Development

```bash
pip install -e .
python -m unittest discover -s tests -v
```

Source layout:

```
src/gretong/
  cli.py        commands and argument handling
  service.py    serve / start / stop / status / panel data
  server.py     aiohttp gateway, OpenAI + Anthropic translation
  upstream.py   pooled Workers AI client, error classification
  vault.py      AES-256-GCM pool and account states
  catalog.py    store/catalog.json offers and @grt/ naming
  combos.py     rotate / sticky combo router
  prompts.py    caveman / rtk / ponytail directives
  mailbox.py    temp-mail providers, mail store, verification parsing
  egress.py     proxies, WARP slots, ipify probes, burn store
  browser.py    Chromium launch + CDP client + DOM helpers
  farmer.py     farm supervisor and sign-up flow
  iii.py        native III engine: dynamic catalog, routing, CLI streaming
  relay.py      standalone stdlib OpenAI-compatible III relay
  update.py     release feed cache
  redact.py     secret redaction in logs
```

## Credits

* Original binary and installer: [TkgJamuKeliling/gretong](https://github.com/TkgJamuKeliling/gretong) (MIT).
* Reimplementation: [oyi77/gretong](https://github.com/oyi77/gretong).
