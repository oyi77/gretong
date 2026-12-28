# Standalone relay (9Router)

`gretong relay --port 30200` (or `python -m gretong relay`) serves the same
engine without the gateway.  It uses only the Python standard library, so it
runs under any Python 3.10+:

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/v1/models` | live catalog (`id`, `owned_by: "opencode"`, limits, capabilities); bearer auth if enabled |
| POST | `/v1/chat/completions` | OpenAI chat completions, stream SSE or JSON; any path ending in `chat/completions` is accepted; tools, images and soft hints supported |
| GET | `/health` | public health: CLI, exits, catalog freshness, stats, active cooldowns, auth/monitor state |

**Optional bearer auth.** Relay `/v1/*` endpoints are open by default so
existing clients such as 9Router keep working.  Set `III_RELAY_TOKEN` (or
`relay_token` in `store/iii.json`) to require
`Authorization: Bearer <token>` (or `X-API-Key: <token>`).  `/health` stays
public for local monitoring.  When calling the sync command against a
token-protected relay, pass `--token` or set `III_RELAY_TOKEN`.

**Logging and monitoring.** The relay tees every log line to stdout and to a
rotating `logs/relay.log` (1 MB × 3 backups).  A background monitor checks
health every `III_RELAY_MONITOR_S` seconds (default 300, minimum 15) and logs one
compact heartbeat line per interval covering exit up/down state, catalog count,
source, staleness, active/request counters and cooldowns.  Errors and sync
changes are logged only when they change, so idle output stays quiet.  The same
status is available from `/health` under `monitor`.

**Timeout tuning.** Per-attempt timeout defaults to 300 s (`III_TIMEOUT`).
The launcher `C:\opencode\relay.py` clamps the historical service setting
`III_TIMEOUT=900` down to 300 s by default; set `III_TIMEOUT_CAP=0` to disable
that clamp or set another cap in seconds.  Existing service environments still
require a service restart to pick up launcher changes.

**Reliability and automatic fallback.** The relay shares `store/iii.json` and
the persisted cooldown state with the gateway.  Quota errors preserve the
upstream `status`, `Retry-After`/`retryAfterMs` and error `kind`; routes cool
down for the upstream retry window and responses carry `Retry-After` (seconds)
on `429`.
When every III route is cooling or the queue is saturated, the relay can
forward the request to a sibling gateway instead of failing:

```bash
gretong-py iii set fallback_base_url http://127.0.0.1:20218/v1
gretong-py iii set fallback_model @grt/qwen3.8-27b
# optional: gretong-py iii set fallback_token <bearer-token>
```

Environment overrides: `III_FALLBACK_URL`, `III_FALLBACK_MODEL`,
`III_FALLBACK_MODELS` (comma-separated ordered list), `III_FALLBACK_TOKEN`,
`III_FALLBACK_TIMEOUT` (default 120 s) and `III_FALLBACK_FIRST`
(`fallback_first` in `store/iii.json`).  `fallback_models` is the ordered list
of gateway models tried before giving up; the legacy `fallback_model` remains
the primary and may also be a comma-separated list (the two are merged and
deduplicated).  Each entry must be a non-III `@grt/...` model (for example a
Workers AI offer); the relay rewrites `model` and forwards both JSON and SSE
streaming responses.  A gateway stream failure arrives as an HTTP `200` SSE
error event, so the relay inspects the first event before committing its own
response: an error event counts as a failed model and falls through to the
next fallback model and then the direct III lane.  If the fallback is not
configured or every model fails, the relay answers with the original
`429`/`503` payload and `Retry-After`.  `/health` reports `max_queue`, `queue`,
`limit_cooldown_s`, the `rotation` configuration and `fallback` state
(including `first` and the `models` list), and answers `503` with `"ok":false`
if the runtime health probe fails.  Streaming responses pass through a bounded
queue with backpressure; if the client disconnects or the upstream stream
fails after headers were sent, the pump is cancelled and upstream chunks are
always closed, and an upstream failure is sent to the client as an SSE error
event (`RELAY_STREAM_FAILED`) instead of a clean end.  The fallback SSE peek
is bounded in bytes, line length and time so a malformed stream cannot hang
the relay.

**Workers-first mode for remote clients.** The default relay now serves III
through the stateless `direct` transport, so prompts from another device or
machine carry only their own context — the relay never applies this machine's
`caveman`/`rtk`/`ponytail` prompt modes to relayed requests, and marks
gateway fallbacks as passthrough so the gateway does not add them either.
`fallback_first` is still available to
route to the Workers AI gateway first and keep III only as a secondary lane
when the Workers pool is unavailable — useful when the per-IP opencode free
quota is exhausted, and essential if someone opts into the legacy
`transport: "cli"` lane: that CLI is an agent rooted at `store/iii.json`'s
`work` directory (for example `C:\opencode\work`) with `--auto`, so remote
prompts could be answered with this machine's local workspace context.  Set
`fallback_first` to prefer the Workers AI gateway:

```bash
gretong-py iii set fallback_first true
# equivalently: set III_FALLBACK_FIRST=1 for the relay process
```

`fallback_first` is ignored unless both `fallback_base_url` and at least one
fallback model are configured.  It applies to `/v1/chat/completions` JSON and
streaming requests, but **not** to explicit opencode model names: requests
whose model starts with `@grt/iii/`, `iii/`, `opencode/`, `oc/` (or the
`@grt/iii` / `iii` root aliases) always go straight to the III engine and never
fall back to Workers AI, so `@grt/iii/...` keeps its normal breaker and per-IP
last-resort behaviour even while Workers-first mode is on.  Because the Workers
pool can answer transiently with
`429` while another account is cooling or rotating, the relay tries every
configured fallback model in order, and if the first gateway pass fails and the
direct III lane also ends in a `429`/`503`, it retries the fallback models once
before returning the error.  Streaming error events returned by the gateway
with HTTP 200 are detected before the relay sends headers to the client, so
they trigger the same fallback path instead of being passed through as a
successful stream.

**LAN access.** The relay binds to `127.0.0.1` by default.  To serve other
devices on the LAN or a Tailscale network, start it with `--host 0.0.0.0`
(or `III_RELAY_HOST=0.0.0.0`) and always set `III_RELAY_TOKEN` / `relay_token`
so `/v1/*` requires `Authorization: Bearer <token>`.  `/health` remains
public.  The shared `store/iii.json` is re-read per request, so setting
`fallback_first` does not require restarting a running relay.  Keep relay and
gateway processes supervised (NSSM service or a logon scheduled task) so they
come back after a reboot or crash.

For example, on Windows a second relay can listen on `0.0.0.0:30201` with
`III_RELAY_HOST=0.0.0.0`, `III_FALLBACK_FIRST=1` and a token read from
`store/relay-lan.token`.  Point 9Router's "III Relay" provider at
`http://127.0.0.1:30201/v1` and use that token as its API key; 9Router itself
listens on all interfaces, so other devices can call
`http://<LAN-IP>:30138/v1` with a 9Router key, or call the relay directly at
`http://<LAN-IP>:30201/v1` with the relay token.  The gateway stays on
`127.0.0.1` and should not be exposed without its own protection.
`scripts/gretong-guard.ps1` is a user-level keeper for the gateway and the LAN
relay; register it as a scheduled task at logon and every five minutes (no
admin rights required).  It probes `GET /health` (not just the listening port),
so a hung process that still owns its socket is restarted; before restarting
it only kills the port owner whose command line matches the gretong service.

**9Router combo sync.** The relay can synchronise 9Router's combo to the live
catalog:

```bash
gretong-py relay sync-nine-router --dry-run
gretong-py relay sync-nine-router
# or read the ids from a running relay (works with token auth)
gretong-py relay sync-nine-router --from-relay http://127.0.0.1:30200/v1/models --token "$III_RELAY_TOKEN"
```

It rewrites the combo row (default `iii`) to `iii/<live-id>` names, updates the
matching provider connection's `defaultModel` only when needed, and skips
backups/writes entirely when nothing changed.  Before any write it takes a
consistent sqlite backup next to the DB (`data.sqlite.bak-YYYYMMDD-HHMMSS`)
using sqlite's online backup API, which safely handles 9Router's WAL mode.
Options: `--db PATH` (default auto-detected `%APPDATA%\9router\db\data.sqlite`,
or `NINEROUTER_DB`), `--combo NAME`, `--prefix P`, `--dry-run`.  Set
`III_SYNC_NINE_ROUTER=1` to let the relay monitor run the same sync
automatically whenever the live catalog changes.

Existing clients that still send stale model names (for example
`minimax-m3.1-flash-free` or `deepseek-v4.1-flash-1214-free`) are mapped to the
closest live model, or to the default model; set `III_STRICT_MODELS=1` to
answer `404` instead.  That compatibility fallback keeps older clients and
unsynced combos working while the stored combo is updated.  Upstream limit responses are returned as HTTP 429
`{"error":{"message":"free usage limit reached or the upstream refused the request","type":"rate_limit_error","code":"rate_limit_exceeded",...}}`
with a `Retry-After` header (seconds) derived from the upstream `Retry-After`
header or body `retryAfterMs` when present.  The opencode free-tier quota is
counted per egress IP (not per account, profile or transport) and all
`*-free` models share one bucket; the upstream error carries a dynamic
`Retry-After` / `retryAfterMs` until the bucket resets.  The daily bucket
resets at `00:00 UTC` (`07:00` WIB).  In legacy `cli` mode, if a profile holds
an OAuth credential whose quota is exhausted, every route reports
`free usage limit reached`; pointing `III_PROFILE` at a profile with an empty
`.local/share/opencode` uses the anonymous per-IP quota instead.  With the
Psiphon exits healthy and `direct_first` off, requests use those exit IPs
without spending a direct attempt on an exhausted IP; each failing route is
cooled down for its own retry window and the engine fails over to the other
route.  When every route is cooling, requests fail fast with `429` +
`Retry-After` (or go to the configured gateway fallback model) instead of
retrying exhausted routes.

Real capacity for high traffic requires either many distinct egress IPs (HTTP
proxies, Tor/usque listeners, and/or WARP SOCKS5 slots in `exits` / `exit_file`
/ `warp/*.conf`, with Tor/usque enabled) or a fallback lane outside the III
per-IP quota (Workers AI via `iii_fallback_models`, or the relay's
`fallback_base_url`).  A single exhausted
egress IP cannot be fixed by raising `max_parallel` or timeouts.  The `direct`
transport can use SOCKS5 WARP slots and rotate them on `429` as described
above, but rotation is best-effort: shared WARP IPs may already be exhausted,
and the legacy `cli` lane still requires HTTP proxies because the CLI rejects
SOCKS.

`C:\opencode\relay.py` is now a thin launcher for this module: the service
command (`python C:\opencode\relay.py --port 30200`) is unchanged, and the
`III_CLI`, `III_PROFILE`, `III_WORK` layout is still honoured when
`transport: "cli"` is selected.  The direct default needs none of those.  The
launcher reuses `~/.gretong` (so the gateway and relay share `store/iii.json`,
the cooldown state and the model cache) and falls back to
`C:\opencode\gretong-home` when that directory is not writable for the service
account.  Restart the relay service once (as administrator) to replace the
running legacy process and activate the new engine/timeout cap.

Back to the [README](../README.md).
