# III free-model engine

Full reference for the opencode.ai lane. Back to the [README](../README.md).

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

## III parameter support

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

