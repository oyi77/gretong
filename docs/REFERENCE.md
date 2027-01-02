# Reference

Long-form notes, internals and full command list. Back to the [README](../README.md).

## Architecture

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
            │   transient 401/403/5xx parked, burned only on     │
            │   clear credential failures                        │
            └───────────────┬────────────────────────────────────┘
                            ▼
     Workers AI OpenAI-compatible endpoint (Cloudflare)
       {base}/accounts/{account_id}/ai/v1/chat/completions
```

The gateway also exposes the **III engine** (`src/gretong/iii.py`) for free
opencode.ai models as `@grt/iii/<id>` — right next to Workers AI models and
inside the same combos.  By default it is a **stateless HTTP inference bridge**:
the caller's OpenAI payload (messages, tools, sampling options, stream) is
forwarded verbatim to the upstream chat-completions endpoint, with no local
workspace, agent prompt, session or CLI involved:

```
  @grt/iii/<id> ──▶ III engine (async)
                      │  dynamic catalog (store/iii-models.json)
                      │  pooled HTTP/SOCKS5 exits (round-robin/sticky/random)
                      │  per-route cooldowns + async liveness/protocol probes
                      │  WARP/Tor/usque exits (auto-supervised, zero-config)
                      │  hedged first round + rotate-and-retry on 429
                      │  pool-exhaustion breaker -> per-IP last resort
                      ▼
                POST https://opencode.ai/inference/openai/v1/chat/completions
                  Authorization: Bearer public
                  User-Agent: opencode/latest/2.2.7/cli   (plain header)
```

`opencode-cli.exe` is **not** a pure inference client: it is an agentic
workspace runner (`opencode-cli.exe run --standalone ... --auto`) that injects
its local agent prompt, environment block, working directory and tool catalog
into every request, and can call local tools.  That is why the old CLI lane
could answer remote prompts with context from this machine.  The legacy lane
is still available with `transport: "cli"` (`III_TRANSPORT=cli`), but it is
opt-in; the default `transport: "direct"` needs no CLI binary, profile or
work directory at all.

The same engine powers a standalone OpenAI-compatible relay
(`gretong relay --port 30200`), a drop-in replacement for the old static
`C:\opencode\relay.py` used by 9Router.

The **farmer** (`src/gretong/farmer.py`) runs in the background while the
gateway is up and the pool has fewer healthy accounts than the target (4):

1. Probe an exit route from `GRETONG_PROXIES`, `proxies.txt`, WARP wireproxy
   SOCKS5 slots, or direct; if direct is cooling/burned, fall back to the live
   local exits published by the egress supervisor in `egress/state.json`
   (Tor/usque).  Each route is probed against a list of public IP endpoints
   (`api.ipify.org`, `api64.ipify.org`, `ifconfig.me/ip`,
   `checkip.amazonaws.com`, `ipv4.icanhazip.com`; override with
   `GRETONG_PROBE_URLS`).  A failed probe only parks the non-direct route for a
   cooldown; the direct connection is never parked by a probe.  When every
   non-direct route is cooling, the rotate script (`warp/rotate.ps1` or
   `GRETONG_ROTATE_SCRIPT`) is run for the route's port and the parked entry is
   cleared before retrying.
2. Open a disposable mailbox.  Providers are tried in order
   `tempmailkey` → `guerrilla` → `fmail` → `mail.tm` → `mail.gw`
   (`tempmailkey.com` is keyless and its `.com` domains are accepted by
   Cloudflare), skipping providers/domains that are cooled; a refused domain is
   cooled and the next domain is tried.
3. Launch Chrome/Edge/Brave/Chromium **headless** (`--headless=new`) by default
   so the background farmer never pops windows; set `GRETONG_BROWSER_HEADFUL=1`
   (or `GRETONG_BROWSER_HEADLESS=0`) to watch a session interactively.  Every run
   gets a throwaway profile (`browser/slot-N-<hex>`) so the Cloudflare sign-up
   never inherits an old session.  The profile is deleted after the run, and
   Chrome is always killed as a process tree.
4. Drive the Cloudflare dashboard sign-up page over CDP with trusted input:
   `Input.insertText` for the form, trusted mouse events for the Turnstile
   widget and submit button.  A sign-up refusal (`429`/error body) cools the
   acting proxied route/network for the cooldown window; direct's cooldown is
   capped by `GRETONG_FARM_LIMIT_WAIT` so the next retry is not stranded without
   a route when proxies are down.
5. Open the Cloudflare verification e-mail, follow the verification link when
   present, and call `PUT /api/v4/user/email-verification` with the token.
   The result is confirmed with `GET /api/v4/user` (`email_verified`); if the
   link was not enough the token is submitted directly, and as a last resort the
   e-mail is resent once (`DELETE`) and a fresh message is awaited.
6. Create an API token with the **Workers AI Read/Write** permission groups
   from the logged-in page, confirm the token answers a tiny prompt on a free
   model with retries, and store the account in the encrypted pool.

Every step emits `evt-farm-*` diagnostic lines and never crashes the gateway.
Failure classes (`Network`, `Unknown`), reasons (``no exit route answered a
probe`, `verification was refused`, `no confirmation mail arrived`, ...),
domain cooldowns and burned routes/networks mirror the original binary.

## Full CLI command list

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
gretong pool requeue ACCOUNT_ID | --burned   return parked/burned accounts to the pool
gretong pool refresh       refresh the model catalog using a pooled account
gretong farm [once]        run one farming round in the foreground
gretong iii [status]       show III engine, catalog, exits, cooldowns and stats
gretong iii models [--refresh]   list live III models (dynamic catalog)
gretong iii refresh        refresh the III catalog from the opencode.ai /models feed
gretong iii test [MODEL] [--proxy URL]   run a tiny "say ok" request
gretong iii on|off|config  enable/disable or print III configuration
gretong iii set KEY VALUE  update a setting in store/iii.json
gretong relay [--port N]   run the standalone OpenAI-compatible III relay
gretong relay start [--port N] | stop | status   manage it in the background
gretong relay sync-nine-router [--db PATH] [--combo NAME] [--prefix P]
                 [--from-relay URL] [--token TOKEN] [--dry-run]
                             sync 9Router's combo with the live III catalog
```

## Combo rotation

`gretong combo add mix @grt/qwen3.8-27b @grt/gemma-4-26b-a4b-it --sticky 2`

A combo is exposed as `@grt/<name>` in `/v1/models`.  With `rotate` on
(default) each model takes `sticky` consecutive requests before the next one;
`--no-rotate` always starts from the first model.  If a model fails, the
request falls through to the next model in the combo and then to another
pooled account.  If everything fails the gateway answers

* non-stream: `503` with `GRT_ALL_LANES_FAILED`
* stream: `200 text/event-stream` with a single `data: {"error": ...}` event

## HTTP API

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

## Prompt modes

`caveman`, `rtk` and `ponytail` in `store/config.json` activate prompt
directives (`off`, `lite`, `full`, `ultra`; `rtk` is boolean).  The directive
is appended to the system message or inserted as a new system message before
the request goes upstream.

These modes are local gateway preferences: they apply to requests sent
directly to the gateway.  Requests arriving through the standalone relay are
forwarded with **passthrough context** — the caller's own messages (system,
user, assistant, tool) are sent unchanged, and when the relay falls back to a
sibling gateway it marks the request with the internal `X-Gretong-Context:
passthrough` header so the gateway does not inject its local prompt modes
either.  A remote caller's context therefore never mixes with this machine's
system prompt or workspace.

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
  `/v1/random`, guerrillamail ajax, tempmailkey), CDP browser driving
  `dash.cloudflare.com` sign-up with an injected `fetch`/XHR hook for
  `/api/v4/user*` and `/profile/api-tokens`, WARP wireproxy SOCKS5 slots,
  multi-endpoint IP probes, burn store, per-slot mail store, `evt-farm-*`
  diagnostics.
* Upstream inference paths `/accounts/{id}/ai/v1/chat/completions` and
  `/public/inference/openai/v1/models` (the original assembles parts of the
  host dynamically; this implementation uses Cloudflare's documented
  endpoints, overridable via `GRETONG_UPSTREAM_BASE`).

Known differences / limits:

* The legacy `pool.enc` format is not decrypted (unknown KDF/AEAD layout);
  it is preserved under a `.legacy-*` name and a fresh vault is used.
* The browser sign-up flow drives the live Cloudflare anti-bot page and
  Turnstile with trusted CDP input.  It works when the exit route, the
  mailbox domain, the installed Chrome version and Cloudflare's current
  sign-up UI cooperate (tempmailkey `.com` domains and a browser that can
  clear Turnstile are the tested happy path; the farmer runs headless by
  default, with `GRETONG_BROWSER_HEADFUL=1` available for debugging), but it
  remains an arms race: a proxy that is down,
  a domain refused by Cloudflare or a UI change can still make a round fail.
  The closed-source binary behaves the same way; this repo does not bundle any
  solver or bypass credential.  Failures are classified and parked/burned so
  the next round can use another route/mailbox.
* `update` prints the upgrade instructions instead of swapping the running
  binary in place.
* The original TUI is replaced by a lightweight status panel.
* The default `direct` III transport forwards sampling fields and tool calling
  natively.  Only the opt-in legacy `cli` transport has the old limitations:
  its `run` command exposes no sampling flags, so `temperature`/`max_tokens`/
  `stop` are only soft prompt hints and other sampling fields are ignored;
  tool calling there is prompt-emulated and depends on model compliance, and
  tool-enabled streams are buffered before SSE conversion.  See
  "III parameter support" above.
* Relay bearer auth is optional and off by default; enable it with
  `III_RELAY_TOKEN` after confirming client headers.  A running legacy
  `iii-relay` service needs one administrator restart to load the thin
  launcher/new engine (and the 300 s timeout cap).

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
  iii.py        native III engine: dynamic catalog, routing, stateless direct HTTP + legacy CLI transports
  relay.py      standalone stdlib OpenAI-compatible III relay
  update.py     release feed cache
  redact.py     secret redaction in logs
```

## Credits

* Original binary and installer: [TkgJamuKeliling/gretong](https://github.com/TkgJamuKeliling/gretong) (MIT).
* Reimplementation: [oyi77/gretong](https://github.com/oyi77/gretong).
