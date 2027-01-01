# Configuration and files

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

## Environment

| Variable | Purpose |
| --- | --- |
| `GRETONG_HOME` | home directory (default `~/.gretong`) |
| `GRETONG_PROXIES` | comma-separated proxy URLs for farming (first priority) |
| `GRETONG_BROWSER` | path to chrome / msedge / brave / chromium |
| `GRETONG_BROWSER_HEADLESS` | farmer browser mode; headless (`--headless=new`) is the default, set `0` to show the window while debugging a challenge |
| `GRETONG_BROWSER_HEADFUL` | set `1` as an alias for `GRETONG_BROWSER_HEADLESS=0` (visible browser window) |
| `GRETONG_BROWSER_WINDOW_POS` | headful browser window position (default `80,80`) |
| `GRETONG_BROWSER_WINDOW_SIZE` | browser viewport/window size (default `1280,1000`) |
| `GRETONG_UA_VANILLA` | if set, use a regular Chrome UA string (headless mode always sends a regular Chrome UA, never `HeadlessChrome`) |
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

Back to the [README](../README.md).
