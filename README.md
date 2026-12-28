# gretong

Local OpenAI- and Anthropic-compatible gateway for free-tier Workers AI models
and free opencode.ai models (served through a stateless HTTP inference bridge
by default, with the legacy III CLI as an opt-in transport), with a dynamic
model catalog, an encrypted account pool and an automated account farmer.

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
   SOCKS5 slots or direct.  Each route is probed against a list of public IP
   endpoints (`api.ipify.org`, `api64.ipify.org`, `ifconfig.me/ip`,
   `checkip.amazonaws.com`, `ipv4.icanhazip.com`; override with
   `GRETONG_PROBE_URLS`).  A failed probe only parks the non-direct route for a
   cooldown; the direct connection is never parked.  When every non-direct
   route is cooling, the rotate script (`warp/rotate.ps1` or
   `GRETONG_ROTATE_SCRIPT`) is run for the route's port and the parked entry is
   cleared before retrying.
2. Open a disposable mailbox.  Providers are tried in order
   `tempmailkey` → `guerrilla` → `fmail` → `mail.tm` → `mail.gw`
   (`tempmailkey.com` is keyless and its `.com` domains are accepted by
   Cloudflare), skipping providers/domains that are cooled; a refused domain is
   cooled and the next domain is tried.
3. Launch Chrome/Edge/Brave/Brave **headful** (set
   `GRETONG_BROWSER_HEADLESS=1` for headless) with a throwaway per-run profile
   (`browser/slot-N-<hex>`) so the Cloudflare sign-up never inherits an old
   session.  The profile is deleted after the run, and Chrome is always killed
   as a process tree.
4. Drive the Cloudflare dashboard sign-up page over CDP with trusted input:
   `Input.insertText` for the form, trusted mouse events for the Turnstile
   widget and submit button.  A sign-up refusal (`429`/error body) burns the
   acting route/network for the cooldown window.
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

## Install

### One-line installers

Windows (PowerShell, installs the Python package from this repo):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/oyi77/gretong/main/install.ps1 | iex"
```

Linux / macOS:

```sh
curl -fsSL https://raw.githubusercontent.com/oyi77/gretong/main/install.sh | sh
```

### Standalone Windows binary (no Python required)

Download the latest release executable and run it:

```powershell
irm https://github.com/oyi77/gretong/releases/latest/download/gretong-windows-x64.exe -OutFile gretong.exe
.\gretong.exe start
```

The same executable is the full CLI (`gretong.exe --help`, `start`, `stop`,
`status`, `serve`, `relay`, `iii`, ...).  The [releases
page](https://github.com/oyi77/gretong/releases/latest) also carries the Python
wheel and source archive.  Python package installs still need Python 3.10+,
`pip` and `git`; `scripts/build-release.ps1` rebuilds all release artifacts
locally.

### Manual Python install

```bash
pip install "git+https://github.com/oyi77/gretong.git"
# or from a checkout (editable)
pip install -e .
```

Both `gretong` and `gretong-py` console scripts run the same CLI.  On Windows
an older Rust `gretong.exe` may already sit earlier on `PATH`; use `gretong-py`
(with the Python 3.12 install: `py -3.12 -m pip install -e .`) to invoke this
Python implementation without replacing that binary.

The same installer scripts live in the repo root and work from a checkout:
`install.cmd` (calls `install.ps1`) on Windows and `./install.sh` on Linux /
macOS.  `install.ps1` and `install.sh` also work as local files outside a
checkout.

SOCKS5 support for WARP routes (`aiohttp-socks`) is included in the core
dependencies, so `pip install` already enables SOCKS5 routes; the historical
`pip install "gretong[socks]"` extra remains as an alias.  The `direct`
transport also speaks SOCKS5/SOCKS5h, SOCKS4 and HTTP proxies using only the
standard library, so the standalone relay needs no extra dependency for WARP
slots or HTTP exits.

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

### III free-model engine

* **Transports.** `transport: "direct"` (default; `III_TRANSPORT=direct`) is a
  stateless OpenAI-compatible HTTP bridge.  `messages` (including image parts
  and `tool` / `assistant.tool_calls` history), `tools`, `tool_choice`,
  `temperature`, `top_p`, `max_tokens`, `max_completion_tokens`, `stop`,
  `presence_penalty`, `frequency_penalty`, `seed`, `response_format`,
  `parallel_tool_calls`, `reasoning_effort`, `stream` and `stream_options` are
  sent to upstream unchanged; the response (JSON or SSE) is passed back with
  the public `@grt/iii/<id>` model name.  The upstream endpoint is derived from
  `III_MODELS_URL` (`.../models` -> `.../chat/completions`).  Requests carry
  `Authorization: Bearer public` and the official CLI's `User-Agent` header
  (`III_DIRECT_USER_AGENT` overrides it); no account, token, workspace or CLI
  is required.  `transport: "direct"` accepts HTTP and SOCKS5/SOCKS4 exits,
  discovers local WARP wireproxy slots (`warp/*.conf`), and uses local Tor
  SOCKS5 and usque/WARP HTTP proxies automatically through the zero-config
  egress supervisor (`auto_egress`, on by default; explicit
  `include_tor`/`include_usque` discovery is also available); WARP, Tor and
  usque routes can be rotated on upstream `429` (see *WARP route rotation on
  429* and *Local egress methods*).  `transport: "cli"` keeps the legacy
  `opencode-cli.exe run --standalone --format json --model opencode/<id> --auto`
  lane (agentic, rooted at `work`, soft-hint parameters and prompt-based tool
  shims) for users who explicitly want it.  The `direct` default is also what
  keeps prompts from other machines free of this machine's local context.
* **Dynamic catalog.** `store/iii-models.json` is fetched from
  `https://opencode.ai/inference/openai/v1/models` (chat models with zero text
  price exposing `chat-completions` or `responses`).  That feed is authoritative:
  every matching model is listed, even when the installed CLI's
  `opencode-cli.exe --standalone models` output differs for the active profile.
  Set `verify_cli_models` (`III_VERIFY_CLI_MODELS=1`) to optionally intersect
  the feed with the CLI-advertised list; it is off by default.  Nothing is
  hard-coded: the builtin list is only an offline fallback.  The catalog
  refreshes on start, when stale (`III_MODELS_TTL`, default 1800 s) and from the
  background refresh loop every 60 s.
* **Naming.** Public names are `@grt/iii/<id>` in the gateway's `/v1/models`.
  The gateway only accepts `@grt/...` names (`@grt/iii/<id>`, `@grt/iii`, or
  `@grt/<combo>`); `#tag` suffixes are ignored.  The standalone relay lists and
  accepts the bare `<id>`, plus `iii/<id>`, `opencode/<id>`, `oc/<id>` and
  fuzzy fallback for stale names.  The default model is
  `deepseek-v4.1-flash-free` (then `mimo-v2.6-flash-free`, `big-pickle`,
  `iceman-free`, otherwise the first live model); override it with
  `gretong iii set default_model <id>`.
* **Routing and backpressure.** Every request tries direct first (unless
  `direct_first` is off), then the configured exits in the order selected by
  `exit_policy` (`rotate` round-robin by default, `sticky` stays on the last
  successful exit, `random` weighted sampling without immediate repeats; see
  *Egress pool, identity and retries*), skipping routes that are cooling down
  or fail a quick TCP probe.  A failed attempt fails over to the next route.
  Quota/limit failures (`429`, `retryAfterMs`, `Retry-After`) cool the route
  down for the upstream `retryAfterMs` (falling back to `limit_cooldown_s`,
  default 300 s); other failures use `direct_cooldown_s` / `exit_cooldown_s`.
  Upstream `Retry-After` headers and body `retryAfterMs` values are both
  honoured.  When every route is cooling, requests fail fast with `429` +
  `Retry-After` (or the remaining shortest cooldown) without attempting any
  route, unless a bounded limit-retry window is configured.  Cooldowns are
  persisted to `store/iii-cooldowns.json` (disable with
  `persist_state=false` / `III_PERSIST_STATE=0`) so a gateway or relay restart
  does not immediately retry an exhausted route.  The shared cooldown file is
  updated as a locked read-merge-write (and refreshed before routing), so the
  gateway and relay cannot overwrite each other's cooldowns; recovering a route
  drops only that route's entry.
* **Bounded queue.** `max_parallel` (`III_MAX_PARALLEL`) bounds concurrent
  upstream attempts (HTTP requests or CLI runs); `max_queue` (`III_MAX_QUEUE`,
  default 64) bounds waiters and
  `queue_timeout_s` (`III_QUEUE_TIMEOUT`, default 20 s) bounds how long a
  request may wait for a slot.  Overflow or timeout answers `429` with
  `Retry-After` instead of growing memory unboundedly.  A work slot is held
  only for the actual upstream attempt (and, once committed, for a live
  stream), never while waiting, sleeping between limit-retry rounds or
  rotating an exit.  Streaming responses use a bounded queue with
  backpressure to the upstream socket/process, so a slow client cannot make
  memory grow without bound.
* **Exit lists.** `exits` accepts comma-separated or list values (bare
  `host:port` defaults to `http://`).  `exit_file` (`III_EXITS_FILE`) adds one
  or more proxy URLs per line (`#` comments allowed, comma lists accepted) and
  is re-read on every route plan, so proxies can be rotated or appended without
  restarting.  The `direct` transport accepts `http://` (absolute-form HTTP and
  CONNECT tunnels for HTTPS) and `socks5://` / `socks5h://` / `socks4://` /
  `socks4a://` proxies natively.  When `transport` is `direct`, local WARP
  wireproxy slots are discovered automatically from `warp/*.conf`
  (`[socks5] BindAddress = ...`, `0.0.0.0` mapped to `127.0.0.1`) and appended
  to the exit list; disable with `include_warp: false` (`III_INCLUDE_WARP=0`).
  Optional local Tor and usque exits are covered in *Local egress methods*.
  `transport: "cli"` still excludes SOCKS/WARP exits because the legacy
  `opencode-cli.exe` lane rejects SOCKS (`UnsupportedProxyProtocol`) and needs
  HTTP proxies.
* **Local egress methods (automatic).** Besides Psiphon/HTTP proxies in
  `exits`, the `direct` transport can use several local egress methods.  They
  are all pooled per request, get their own cooldowns/failover, and remain
  best-effort (a shared IP can still be rate-limited by upstream).  With
  `auto_egress` on (default, `III_AUTO_EGRESS=0` to disable), the gateway and
  relay entry points start one **egress supervisor** per `GRETONG_HOME`,
  which keeps the local methods alive with no manual steps and publishes the
  usable exits in `egress/state.json`; the engine merges those URLs into the
  `direct` pool automatically.  The supervisor adopts an already working
  local listener instead of binding a second copy, and launches its own
  detached process when a service is missing or dies:
  * **WARP WireGuard (`warp/*.conf`).** Local `wireproxy` SOCKS5 slots are
    discovered automatically (`include_warp`, default on) and rotated through
    `warp/rotate.ps1` on limit/dead-tunnel errors as described above.  When
    fewer than four `proxy-*.conf` slots are alive, the supervisor launches
    `warp/topup.ps1` (missing helper scripts are copied from the repository),
    which registers WARP devices and starts/replaces `wireproxy` listeners.
    A slot whose `wireproxy` still listens but whose tunnel is dead (it passes
    topup's port check yet fails the SOCKS protocol probe) is healed through
    `warp/rotate.ps1 <port>` instead, one slot at a time with a cooldown.
  * **Tor.** `gretong iii set include_tor true` (`III_INCLUDE_TOR=1`)
    auto-detects `tor_socks_url` (default `socks5h://127.0.0.1:9150`) only
    while its SOCKS port is listening and answers the SOCKS5 greeting.
    `tor_control_url` (default `127.0.0.1:9151`) is used to send
    `SIGNAL NEWNYM` when the Tor route hits a limit or transport error, so the
    next attempt gets a fresh Tor circuit; this requires Tor's control port to
    accept empty authentication (if it needs a password/cookie, rotation
    simply fails and the normal cooldown/failover applies).  NEWNYM is
    throttled by `rotate_min_interval_s` and does not change the upstream
    free-quota reset time.  Without `include_tor`, the supervisor still
    adopts a working listener or starts `tor.exe` (from the bundled desktop
    `deps/tor`, `PATH`, or `$GRETONG_HOME/bin`) on its own data directory with
    `--CookieAuthentication 0`, so NEWNYM rotation works; if the preferred
    port is held by an unusable listener it moves to the next free port pair
    and publishes that URL instead.
  * **Cloudflare WARP via usque (MASQUE).** `gretong iii set include_usque
    true` (`III_INCLUDE_USQUE=1`) auto-detects HTTP proxy listeners listed in
    `usque_exits` (`III_USQUE_EXITS`).  The defaults are the direct HTTP/2
    listener `http://127.0.0.1:41000` and the pre-chained listener
    `http://127.0.0.1:55102`.  The supervisor adopts a working external
    listener on those ports, or registers its own WARP device config
    (`usque register -c $GRETONG_HOME/egress/usque-direct.json -a -n
    gretong-auto`) when missing and runs `usque http-proxy --http2
    --always-reconnect` for the direct listener.  Before a local Tor/usque
    route is used, an async protocol probe runs (SOCKS greeting or an HTTP
    `CONNECT` to the inference edge), so a listener whose tunnel is down (for
    example `CONNECT` returns `503` or stalls) is skipped instead of causing a
    long request hang.
  * **Double layer (WARP/Psiphon → Cloudflare MASQUE).** The supervisor also
    runs a small local TCP CONNECT forwarder and writes
    `egress/usque-chain.json` from the registered device config with
    `endpoint_h2_v4 = 127.0.0.1`.  The chained `usque http-proxy --http2 ...
    -P <forwarder_port>` listener then reaches the Cloudflare MASQUE edge
    through that forwarder, which dials the first usable upstream proxy in
    order: Psiphon HTTP (`127.0.0.1:8123`, `:8125` or `exits` HTTP entries),
    then local WARP SOCKS5 slots as fallback.  This gives a real two-hop exit
    automatically without external helpers; if an external pre-chained
    listener is already working on the configured port it is adopted as-is.
    `double_layer_script` (`III_DOUBLE_LAYER_SCRIPT`) remains available for
    custom chains.
  * **Cloudflare Worker / cloudflared.** A Cloudflare Worker or SSH tunnel
    that exposes an HTTP `CONNECT` proxy can be listed manually in `exits` or
    `exit_file`; `cloudflared`'s local port is a tunnel/metrics endpoint, not
    a forward proxy, so it is not auto-discovered.  Building a Worker requires
    account credentials and cannot be fabricated locally.
  * `include_tor` and `include_usque` default to off as explicit discovery
    switches, but `auto_egress` (default on) makes the supervised Tor/usque
    exits available with no flags; both `transport: "cli"` and
    `auto_egress: false` exclude them.
  * **Hedged first round (`hedge_parallel_attempts`, default 4).** On a cold
    pool the engine races the first planned proxy exits concurrently (capped
    by `max_parallel`, each attempt still holding one work slot) and commits
    to the first success/first chunk, cancelling the losers without recording
    cooldowns for them.  Only the first round is hedged, and only when the
    plan holds at least two proxy exits; rotations and the limit-retry window
    stay sequential.  Set `hedge_parallel_attempts` (or
    `III_HEDGE_ATTEMPTS`) to `0`/`1` for the legacy sequential sweep.
  * **Pool-exhaustion circuit breaker + per-IP last resort
    (`ip_fallback`).** When every exit in a round answers
    `FreeUsageLimitError` and no route cooldown can expire inside
    `limit_retry_window_s`, re-proving exhaustion on every request only
    adds latency.  The engine therefore trips a pool-exhaustion circuit
    breaker after such a round (until the earliest route cooldown ends)
    and sends later requests straight to the keyless per-IP providers
    below, skipping the retry window, rotations and the exit sweep; any
    direct success (or the cooldown expiring, which re-proves the breaker
    with one real attempt) closes it.  The breaker state is persisted in
    `store/iii-cooldowns.json`, so the gateway and both relays share one
    breaker and adopt each other's trips/clears without re-proving.
    Keyless OpenAI-compatible providers meter
    their free allowance **per source IP**: with `include_ip_fallbacks` on
    (default, `III_IP_FALLBACKS=0` disables), once *every* opencode.ai exit
    has failed the engine buffers one attempt through each configured
    provider in order — built in: Pollinations Classic (`openai-fast`,
    1 req/45 s and ≤100 replies/day per IP) and APIsFreeLLM (`free-ai`,
    10k req / 10M tokens per day per IP) — each dialled through the pooled
    local exits (an exit cooling down for opencode.ai is still a fresh IP
    here), so rotating Psiphon/WARP/Tor/usque multiplies the daily
    allowance.  Providers are throttled by `ip_fallback_min_interval_s`
    (default 45 s) and each provider+exit pair cools down independently on
    `429`/errors; streaming requests are answered from the buffered JSON
    body.  Customise with `ip_fallback_providers`
    (`label|base-url|model[|token]`, `III_IP_FALLBACK_PROVIDERS` `;`-joined),
    pin exits with `ip_fallback_exits` (`III_IP_FALLBACK_EXITS`), and tune
    `ip_fallback_timeout_s`.  `/health` exposes the `ip_fallback` block
    (including `quota_breaker` state and hit count).  These allowances are
    small and provider limits change without notice — this tier keeps
    traffic flowing when the opencode.ai bucket is empty; it does not make
    any upstream unlimited.
* **WARP route rotation on 429.** On quota/limit failures or tunnel/connect
  failures for a rotatable route, the `direct` transport runs the rotation
  script for that route's port (`rotate_on_limit`, default on;
  `III_ROTATE_ON_LIMIT=0` disables).  The script defaults to
  `warp/rotate.ps1` (also `$GRETONG_HOME/rotate.ps1`) or `rotate_script`
  (`III_ROTATE_SCRIPT` / `GRETONG_ROTATE_SCRIPT`); PowerShell scripts receive
  `-PortArg <port>`, `.py` scripts receive `<port>` as `argv[1]`, other scripts
  receive `<port>` as `argv[1]`.  With the default WARP script only ports
  present in `warp/*.conf` are rotated; a custom script may rotate any
  configured proxy port.  A script exit code of `0` clears that route's
  cooldown and retries it immediately in the same request; failures or
  timeouts (`rotate_timeout_s`, default 90 s) keep the cooldown and fall through
  to the remaining routes and the normal aggregate `429`.  The WARP script may
  move a slot to a new local port (`warp/proxy-*.conf` is rewritten) when the
  old listener cannot be stopped; the engine re-reads `warp/*.conf` after a
  successful rotation and retries the new route.  Rotation is throttled
  globally and per route (`rotate_min_interval_s`, default 20 s) and capped per
  request (`rotate_max_per_request`, default 2).  When every route is cooling,
  a new request tries a rotation on the least recently tried WARP slot first
  (the global throttle normally limits this to one attempt) so a fresh egress
  can restore service, and a failing slot does not starve the others.
  `gretong iii set` accepts `include_warp`, `rotate_on_limit`,
  `rotate_script`, `rotate_timeout_s`, `rotate_min_interval_s` and
  `rotate_max_per_request`; environment overrides are `III_INCLUDE_WARP`,
  `III_ROTATE_ON_LIMIT`, `III_ROTATE_SCRIPT`, `III_ROTATE_TIMEOUT`,
  `III_ROTATE_MIN_INTERVAL`, `III_ROTATE_MAX_PER_REQUEST` and
  `GRETONG_ROTATE_SCRIPT`.  Rotation is best-effort: it changes the egress IP,
  but shared WARP IPs can already be rate-limited and the upstream free bucket
  still resets at `00:00 UTC` (`07:00` WIB).  `/health` exposes a `rotation`
  block and engine stats include `rotations` and `rotation_failures`.
  The repository ships the matching WARP helper scripts in `scripts/warp/`
  (`warp-common.ps1`, `rotate.ps1`, `topup.ps1`, `up.ps1`) and `install.ps1`
  copies them into `$GRETONG_HOME/warp` (or `~/.gretong/warp`).  `up.ps1`
  provisions the local slots through `topup.ps1` (downloading the official
  `wireproxy` v1.1.3 Windows binary if `wireproxy.exe` is missing) and
  `topup.ps1` rewrites `proxies.txt` with the live `socks5h://` ports.  A slot
  counts as live only when the process recorded in `proxy-N.pid` actually owns
  its listening port, so a dead tunnel pinned by an unkillable leftover
  listener is rebuilt on a fresh port.  The rotation script restarts the
  tunnel, rotates keys, and on the third hop registers a fresh WARP device;
  if the old listener cannot be stopped it moves the slot to a new free port,
  rewrites `proxy-N.conf`, and the engine follows the new port as described
  above.  Rotations are serialized across processes sharing the home dir.
* **Egress pool, identity and retries (Vision-style).** `transport: "direct"`
  remains the default stateless HTTP bridge; this adds the egress-pool layer
  around it without switching back to the CLI transport.
  * **Exit policy.** `exit_policy` (`III_EXIT_POLICY`) is `rotate` (default),
    `sticky` or `random`.  `rotate` keeps the legacy round-robin order.
    `sticky` prefers the last successful exit while it stays healthy.
    `random` uses `exit_weights` (`III_EXIT_WEIGHTS`, JSON object such as
    `{"http://127.0.0.1:8123": 2, "http://127.0.0.1:8125": 1}`, or
    `url=weight;url=weight`) for weighted sampling and avoids repeating the
    previous exit when another healthy route exists.  Cooling and failed-probe
    routes are always skipped first.  `gretong iii set exit_weights '...'`
    accepts the same forms.
  * **Failover statuses.** Pre-commit upstream errors `401, 403, 407, 408,
    409, 425, 500, 502, 503, 504` fail over to the next exit just like `429`
    and transport failures; streaming requests still fail over only before
    the first upstream chunk.  `4xx` request-shape errors are returned without
    burning exits.
  * **Browser-like identity.** Upstream requests are built from a clean header
    set: caller forwarding headers (`X-Forwarded-*`, `Forwarded`, `Via`,
    `X-Real-IP`, `Proxy-Authorization`, hop-by-hop headers, ...) are never
    forwarded.  With `rotate_headers` on (default; `III_ROTATE_HEADERS=0`
    disables), attempts also rotate `Accept-Language` identities.
  * **Optional TLS fingerprint.** `curl_impersonate` (`III_CURL_IMPERSONATE`)
    defaults to off (pure-stdlib HTTP).  Set it to `auto` to use the bundled
    `curl-impersonate.exe` when found, or to an explicit path.  Attempts then
    run through `curl-impersonate --impersonate <profile>` with the same
    proxy/no-proxy routing and sanitized headers.  `curl_impersonate_target`
    selects the default profile (`firefox147`); `curl_impersonate_targets`
    (`III_CURL_IMPERSONATE_TARGETS`, comma-separated) rotates profiles per
    attempt, e.g. `firefox147,chrome136`.  If the binary cannot be found the
    engine silently keeps using the stdlib transport.
  * **Bounded limit retry.** `limit_retry_window_s` (`III_LIMIT_RETRY_WINDOW`,
    default `0` = off) lets a request that hit only limit errors keep retrying
    for at most that many seconds, waiting `limit_retry_interval_s`
    (`III_LIMIT_RETRY_INTERVAL`, default `15`) between rounds and nudging
    rotations/new exits where possible.  The wait ends early when a route
    recovers; otherwise the normal aggregate `429` with dynamic `Retry-After`
    is returned when the window ends.  Retry sleeps never pass the deadline,
    though a rotation started inside the window can still run for up to
    `rotate_timeout_s`; the engine does not wait when no cooldown can expire
    and no fresh route can be produced.
  * **Double-layer hook and automatic chain.** The egress supervisor builds
    the default MASQUE double layer automatically as described in *Local
    egress methods* (Psiphon/WARP -> local CONNECT forwarder -> usque HTTP/2
    chain).  Bundled `wireproxy`/`usque` themselves still cannot dial through
    an upstream proxy, so for a custom chain `double_layer_script`
    (`III_DOUBLE_LAYER_SCRIPT`) may still point to a helper: the engine runs
    it (throttled by `rotate_min_interval_s`) only when the pool is empty,
    then re-reads `exit_file` and retries the new chained exits.  That helper
    must create the chained listeners and write their proxy URLs to
    `exit_file`.
  * WARP rotation remains best-effort and shared WARP IPs can still be
    rate-limited; none of these options can bypass an upstream free bucket
    that is exhausted on every egress.  `/health` exposes `auto_egress`
    (supervisor state), `ip_fallback` (per-IP providers + `quota_breaker`),
    `exit_pool`, `identity`, `limit_retry`, `double_layer_script` and
    `rotation` blocks, and engine stats include `limit_retries`,
    `quota_breaker_hits`, `ip_fallback_attempts` and `ip_fallback_ok`.
* **Gateway fallback.** `iii_fallback_models` in `store/config.json`
  (`GRETONG_III_FALLBACK`, comma-separated) lists Workers AI `@grt/...` models
  that `Gateway.execute` tries automatically when every III attempt fails
  (quota exhausted, queue full, routes cooling).  For example
  `"iii_fallback_models": ["@grt/qwen3.8-27b", "@grt/gemma-4-26b-a4b-it"]`.
  The field is omitted from `config.json` when empty.  Fallback applies to
  both JSON and streaming requests and to `/v1/messages`; when it is not
  configured the gateway returns `429`/`503` with `Retry-After` and the
  structured quota reason instead of the old opaque 503.
* **Reverse fallback (Workers to III).** `workers_fallback_models` in
  `store/config.json` (`GRETONG_WORKERS_FALLBACKS`, comma-separated) lists III
  models tried in order when a Workers AI `@grt/...` request fails because the
  account pool is empty, burned out, or cooling down.  The legacy single
  `workers_fallback_model` (`GRETONG_WORKERS_FALLBACK`) is still accepted, and
  may itself be a comma-separated list; both fields are merged.  Both lanes can
  therefore carry each other's traffic.  When no Workers account is available
  but parked accounts are still cooling, `Upstream` reports the remaining wait
  and the gateway answers `429` + `Retry-After` instead of a bare `503`.
* **Account park vs burn.** Only clear credential failures (a bare `401`,
  permanent auth error codes/phrases) mark an account `burned`.  Other
  `401`/`403`/WAF pages park the account for `15` minutes (or an explicit
  shorter/longer `Retry-After`), and unexpected `5xx`, network errors or
  malformed `2xx` responses park it for `30` seconds.  A daily free-quota
  failure (`4006` / "daily free allocation" / "10,000 neurons", even inside an
  HTTP `200` error envelope) is normalised to upstream `429` and parks the
  account until the next `00:00 UTC` (`07:00` WIB), or longer if upstream sent
  a longer `Retry-After`.  A late success never revives a burned account or
  clears an active park recorded by another request; recover accounts
  explicitly with `gretong pool requeue ACCOUNT_ID` or `--burned`.  Account
  writes are serialised with a cross-process lock.
* **Stream prefetch and error envelopes.** Before a streaming request commits
  to an account, the first SSE bytes are inspected within the request timeout.
  A JSON error envelope, an SSE error event, an empty stream or a missing
  `choices` list is classified like the matching HTTP failure, so the request
  can fail over to the next account/model instead of returning a `200` that is
  really an error.  Non-stream `200` bodies are also rejected when they are an
  error envelope or lack `choices`.  Errors after a stream has committed are
  emitted as an error event rather than ending like a normal completion.
* **Gateway integration.** `GET /v1/models` lists the live `@grt/iii/<id>`
  models, `POST /v1/chat/completions` (stream and JSON) and
  `POST /v1/messages` work, combos can mix Workers AI and III members, and
  `GET /health` includes an `iii` section (CLI, model count, exits, stats,
  cooldowns) plus `pool` account counts; it answers `200` with `"status":"ok"`
  when healthy and `503` with `"status":"degraded"` and an `errors` list when
  the pool or III health probe fails.  Unknown `@grt/iii/...` names answer
  `404 GRT_MODEL_GONE`.
* **Multimodal attachments.** In `direct` mode, OpenAI-style `image_url` parts
  (base64 `data:` URLs or `http(s)` URLs) are forwarded untouched to the
  upstream model — nothing is downloaded or written to this machine's disk.
  In legacy `cli` mode they are materialised as temporary files and attached
  with `--file`; the CLI ignores `--file` when the prompt arrives on stdin, so
  attachment requests pass the folded prompt as a positional argument (and
  require it to fit in 24,000 characters).  Temporary files are always cleaned
  up afterwards.  The selected model must accept image input.
* **Tool calling (OpenAI and Anthropic).** In `direct` mode, `tools`,
  `tool_choice`, `assistant.tool_calls` and `tool` messages are sent natively
  and upstream `tool_calls` (JSON or streamed deltas) are passed back for the
  caller to execute; the gateway/relay never runs local tools.  In legacy
  `cli` mode, tools are translated through a strict prompt-based JSON protocol
  with the CLI's built-in tools disabled, replies are converted to OpenAI
  `tool_calls` (`finish_reason: "tool_calls"`) or Anthropic `tool_use` blocks
  (`stop_reason: "tool_use"`), and tool-using streams are buffered and
  converted to SSE (including Anthropic `input_json_delta` events).

#### III parameter support

In `direct` mode every standard OpenAI chat-completions field is forwarded
natively.  The legacy `cli` mode's `run` command has no sampling flags, so
there parameters are **not** silently claimed to be forwarded:

| Request field | `direct` (default) | `cli` (legacy, opt-in) |
| --- | --- | --- |
| `messages`, `stream`, `tools`, `tool_choice`, `image_url` | Forwarded natively | Prompt translation / temp `--file` attachments |
| `max_tokens`, `max_completion_tokens` | Forwarded natively | Soft prompt hint ("keep under roughly N tokens") |
| `temperature`, `top_p`, `stop`, `presence_penalty`, `frequency_penalty`, `seed`, `response_format`, `parallel_tool_calls`, `reasoning_effort` | Forwarded natively | `temperature`/`stop` soft hints; `top_p`, penalties, `seed`, `response_format`, `parallel_tool_calls`, `reasoning_effort` ignored (no CLI flag) |

Workers AI upstream models keep using the gateway's own parameter forwarding;
the table describes III models and the standalone relay.

#### Standalone relay (9Router)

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

These modes are local gateway preferences: they apply to requests sent
directly to the gateway.  Requests arriving through the standalone relay are
forwarded with **passthrough context** — the caller's own messages (system,
user, assistant, tool) are sent unchanged, and when the relay falls back to a
sibling gateway it marks the request with the internal `X-Gretong-Context:
passthrough` header so the gateway does not inject its local prompt modes
either.  A remote caller's context therefore never mixes with this machine's
system prompt or workspace.

## Configuration and files

Home defaults to `~/.gretong`; override with `GRETONG_HOME`.

```
~/.gretong/
├── gretong.pid            background service pid
├── update.json            {"latest":"1.0.3"} release cache
├── proxies.txt            one proxy URL per line (http:// or socks5://)
├── rotate.ps1 / rotate.sh optional WARP rotation script
├── egress/                auto-supervised local exits: state.json, usque-*.json, logs, tor-data
├── warp/                  wireproxy *.conf SOCKS5 slots + helper scripts (rotate/topup/up)
├── browser/slot-0/        legacy production profile (not used by new farmer runs)
│                          per-run profiles are temporary browser/slot-N-<hex>/ dirs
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
    ├── relay.log          standalone relay log (rotates at 1 MB, 3 backups)
    └── diag-YYYY-MM-DD.log  request diagnostics (redacted)
```

The 9Router database (`%APPDATA%\9router\db\data.sqlite`, WAL mode) lives
outside the gretong home; `sync-nine-router` writes timestamped
`data.sqlite.bak-*` backups next to it before changing anything.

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
| `GRETONG_BROWSER_HEADLESS` | set `1` to run the farmer browser headless (default: headful) |
| `GRETONG_BROWSER_WINDOW_POS` | browser window position (default `80,80`) |
| `GRETONG_BROWSER_WINDOW_SIZE` | browser window size (default `1280,1000`) |
| `GRETONG_UA_VANILLA` | if set, use a regular Chrome UA string |
| `GRETONG_UA_VERSION` | Chrome major version used in the optional UA override (default `131.0.0.0`) |
| `GRETONG_PROBE_URLS` | comma-separated fallback IP probe URLs for farming |
| `GRETONG_PROBE_ATTEMPTS` | token probe attempts per farmed account (default `3`) |
| `GRETONG_PROBE_DELAY` | delay in seconds between token probe attempts (default `4`) |
| `GRETONG_ROTATE_SCRIPT` | script run when all exit routes are cooling |
| `GRETONG_UPSTREAM_BASE` | override `https://api.cloudflare.com/client/v4` |
| `GRETONG_FARM_TARGET` | healthy accounts to keep (default `4`) |
| `GRETONG_FARM_LIMIT_WAIT` | backoff seconds after limit/refusal (default `120`) |
| `GRETONG_SIGNUP_TIMEOUT` | seconds to wait for the sign-up form (default `90`) |
| `GRETONG_MAIL_TIMEOUT` | seconds to wait for confirmation mail (default `120`) |
| `GRETONG_TEMPAPI_BASE` | base URL of a `/api/v1` temp-mail provider |
| `GRETONG_SIGNUP_URL` | override sign-up URL (default `https://dash.cloudflare.com/sign-up`) |
| `III_TRANSPORT` | `direct` (default, stateless OpenAI HTTP bridge) or `cli` (legacy agentic `opencode-cli` lane) |
| `III_DIRECT_USER_AGENT` | `User-Agent` for direct upstream requests (default `opencode/latest/2.2.7/cli`) |
| `III_CLI` | path to the III / opencode CLI (only used when `transport=cli`; default `C:\opencode\opencode-cli.exe` or `opencode-cli` on PATH) |
| `III_PROFILE`, `III_WORK` | profile and working directory for the legacy CLI transport |
| `III_EXITS` | comma-separated exit proxy URLs (default `http://127.0.0.1:8123,http://127.0.0.1:8125`) |
| `III_EXIT_POLICY` | exit pool policy: `rotate` (default), `sticky` or `random` |
| `III_EXIT_WEIGHTS` | weights for `random` policy: JSON object or `url=weight;url=weight` |
| `III_INCLUDE_WARP` | set `1` (default) to auto-discover `warp/*.conf` wireproxy SOCKS5 slots in `direct` mode |
| `III_AUTO_EGRESS` | set `0` to disable the zero-config local egress supervisor (Tor/usque/WARP auto-start and managed exit URLs; default on) |
| `III_INCLUDE_TOR` | set `1` to auto-use the local Tor SOCKS5 exit (default off) |
| `III_TOR_SOCKS`, `III_TOR_CONTROL` | Tor SOCKS5 URL (default `socks5h://127.0.0.1:9150`) and control address (default `127.0.0.1:9151`) for NEWNYM rotation |
| `III_INCLUDE_USQUE` | set `1` to auto-use local usque/WARP HTTP proxy listeners (default off) |
| `III_USQUE_EXITS` | comma-separated usque HTTP proxy URLs (default `http://127.0.0.1:55102`) |
| `III_ROTATE_ON_LIMIT` | set `0` to disable rotation of cooling routes |
| `III_ROTATE_SCRIPT`, `GRETONG_ROTATE_SCRIPT` | custom exit rotation helper (default `warp/rotate.ps1` when present) |
| `III_ROTATE_TIMEOUT`, `III_ROTATE_MIN_INTERVAL`, `III_ROTATE_MAX_PER_REQUEST` | rotation timeout, global/per-route throttle and per-request cap |
| `III_ROTATE_HEADERS` | set `0` to stop rotating browser-like identity headers |
| `III_CURL_IMPERSONATE` | `auto`, explicit path, or empty/`off` (default) for stdlib HTTP; also reads `CURL_IMPERSONATE` when `auto` |
| `III_CURL_IMPERSONATE_TARGET` | curl-impersonate TLS/HTTP2 profile (default `firefox147`) |
| `III_CURL_IMPERSONATE_TARGETS` | comma-separated profiles to rotate per attempt (e.g. `firefox147,chrome136`) |
| `III_LIMIT_RETRY_WINDOW` | seconds a request may keep retrying rate-limited exits (default `0` = off) |
| `III_LIMIT_RETRY_INTERVAL` | seconds between bounded limit-retry rounds (default `15`) |
| `III_DOUBLE_LAYER_SCRIPT` | optional external helper creating chained exits in `exit_file` when the pool is empty |
| `III_TIMEOUT` | per-attempt timeout in seconds (default `300`) |
| `III_TIMEOUT_CAP` | launcher `C:\opencode\relay.py` clamps `III_TIMEOUT` to this value (default `300`; `0` disables) |
| `III_MAX_PARALLEL` | concurrent upstream attempts (default `4`) |
| `III_MAX_QUEUE` | bounded number of requests waiting for a slot (default `64`; `0` rejects immediately when busy) |
| `III_QUEUE_TIMEOUT` | max seconds a request may wait for a slot (default `20`) |
| `III_LIMIT_COOLDOWN` | fallback cooldown seconds for quota errors without `retryAfterMs` (default `300`) |
| `III_EXITS_FILE` | path to a file with one HTTP proxy URL per line, merged with `exits` and re-read per request |
| `III_PERSIST_STATE` | set `0` to disable `store/iii-cooldowns.json` persistence |
| `III_FALLBACK_URL`, `III_FALLBACK_MODEL`, `III_FALLBACK_MODELS`, `III_FALLBACK_TOKEN`, `III_FALLBACK_TIMEOUT` | relay fallback gateway settings when III routes are cooling/exhausted (`III_FALLBACK_MODELS` is a comma-separated ordered list) |
| `III_IP_FALLBACKS` | set `0` to disable the keyless per-IP quota last-resort providers (default on; built-in Pollinations Classic + APIsFreeLLM) |
| `III_HEDGE_ATTEMPTS` | concurrent first-round direct attempts (default `4`, capped by `III_MAX_PARALLEL`; `0` disables hedging) |
| `III_IP_FALLBACK_PROVIDERS`, `III_IP_FALLBACK_EXITS`, `III_IP_FALLBACK_MIN_INTERVAL`, `III_IP_FALLBACK_TIMEOUT` | per-IP fallback provider list (`label|base-url|model[|token]`, `;`-separated), pinned exits, per-provider throttle (default `45` s) and attempt timeout (default `60` s) |
| `III_FALLBACK_FIRST` | relay tries the fallback gateway before III (Workers-first mode) |
| `GRETONG_III_FALLBACK` | comma-separated Workers AI `@grt/...` models the gateway tries when III fails |
| `GRETONG_WORKERS_FALLBACK`, `GRETONG_WORKERS_FALLBACKS` | III model(s) (`@grt/iii/<id>`, comma-separated) the gateway tries in order when a Workers AI request fails and the pool is unavailable |
| `III_MODELS_URL` | model feed for the dynamic catalog |
| `III_MODELS_TTL` | catalog freshness in seconds (default `1800`) |
| `III_DIRECT_FIRST` | set `0` to try exits before direct |
| `III_VERIFY_CLI_MODELS` | set `1` to intersect the opencode `/models` feed with the CLI model list (default off: the feed is authoritative) |
| `III_STRICT_MODELS` | set `1` to reject unknown/stale model names instead of falling back |
| `III_DISABLED` | set `1` to disable the III engine completely |
| `III_RELAY_PORT`, `III_RELAY_HOST` | defaults for `gretong relay` (default `30200`, `127.0.0.1`) |
| `III_RELAY_TOKEN` | optional bearer token required on relay `/v1/*` (default off) |
| `III_RELAY_MONITOR_S` | relay health monitor/sync interval in seconds (default `300`, minimum `15`) |
| `III_SYNC_NINE_ROUTER` | set `1` to auto-sync 9Router's combo from the relay monitor |
| `NINEROUTER_DB`, `NINEROUTER_COMBO`, `NINEROUTER_PREFIX` | 9Router sync target overrides (combo default `iii`) |

Settings in `store/iii.json` (written by `gretong iii set KEY VALUE`):
`enabled`, `transport`, `direct_user_agent`, `cli`, `profile`, `work`, `exits`, `exit_file`, `timeout_s`,
`max_parallel`, `max_queue`, `queue_timeout_s`, `limit_cooldown_s`,
`include_warp`, `include_tor`, `tor_socks_url`, `tor_control_url`,
`include_usque`, `usque_exits`,
`exit_policy`, `exit_weights`, `rotate_headers`, `curl_impersonate`,
`curl_impersonate_target`, `curl_impersonate_targets`, `limit_retry_window_s`,
`limit_retry_interval_s`, `double_layer_script`,
`persist_state`, `fallback_base_url`, `fallback_model`, `fallback_models`, `fallback_token`,
`fallback_timeout_s`, `fallback_first`, `direct_first`, `direct_cooldown_s`, `exit_cooldown_s`,
`models_url`, `models_ttl_s`, `verify_cli_models`, `cli_probe_timeout_s`,
`default_model`, `pinned_models`, `exclude_models`, `strict_models`,
`relay_token`, `monitor_interval_s`, `sync_nine_router`, `nine_router_db`,
`nine_router_combo`, `nine_router_prefix`.  Environment variables win over the
file.

`store/config.json` optionally carries `iii_fallback_models` (a list of
non-III `@grt/...` model names) for gateway fallback,
`workers_fallback_model` (legacy single / comma-separated III
`@grt/iii/<id>` name) and `workers_fallback_models` (ordered list of III
models) for reverse fallback; all are omitted when empty so the default file
shape is unchanged.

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
  sign-up UI cooperate (tempmailkey `.com` domains and a headful browser are
  the tested happy path), but it remains an arms race: a proxy that is down,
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
