"""Command line entry point for gretong."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import __version__, APP_NAME
from .catalog import Catalog, clean_model_inputs, short_name
from .combos import combo_public_name
from .config import Combo, Config
from .paths import ensure_home, home_dir, logs_dir, proxies_file, self_command, store_dir, update_file
from .prompts import normalize_mode

HELP = f"""gretong {__version__} — local OpenAI-compatible gateway for free-tier models

Usage:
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
  gretong pool ...           manage farmed accounts (list, add, rm, refresh)
  gretong farm [once]        run one farming round in the foreground
  gretong iii [status|models|refresh|test|on|off|config|set]
                             manage the native III free-model engine
  gretong relay [--port N]   run the standalone OpenAI-compatible III relay
  gretong relay start|stop|status
                             manage the relay as a background process
  gretong relay sync-nine-router [--db PATH] [--combo NAME] [--prefix P] [--from-relay URL] [--token TOKEN] [--dry-run]
                             sync 9Router's combo with the live III catalog (DB backed up first)

Combo options:
  --no-rotate                always start from the first model
  --sticky N                 keep each model for N requests before rotating

Environment:
  GRETONG_HOME               home directory (default: ~/.gretong)
  GRETONG_PROXIES            comma-separated proxy URLs for farming
  GRETONG_BROWSER            path to chrome / edge / brave / chromium
  GRETONG_BROWSER_HEADFUL=1  show the farmer browser window (default headless)
  GRETONG_UA_VANILLA         use a vanilla Chrome user agent
  GRETONG_ROTATE_SCRIPT      script that rotates WARP endpoints
  GRETONG_UPSTREAM_BASE      override the inference API base URL
  III_CLI                    path to the III / opencode CLI (auto-detected)
  III_PROFILE, III_WORK      profile and working directory for the CLI
  III_EXITS                  comma-separated exit proxy URLs (default :8123,:8125)
  III_EXIT_POLICY            exit pool policy: rotate | sticky | random
  III_EXIT_WEIGHTS           JSON object or url=weight;url=weight map
  III_ROTATE_HEADERS=0       stop rotating browser-like identity headers
  III_CURL_IMPERSONATE       ""=off, auto, or path to curl-impersonate binary
  III_CURL_IMPERSONATE_TARGET  TLS/HTTP2 profile (default firefox147)
  III_CURL_IMPERSONATE_TARGETS comma-separated profiles to rotate
  III_LIMIT_RETRY_WINDOW     seconds to keep retrying rate-limited exits (0=off)
  III_LIMIT_RETRY_INTERVAL   seconds between smart retry rounds (default 15)
  III_DOUBLE_LAYER_SCRIPT    helper that creates chained exits in exit_file
  III_QUEUE_TIMEOUT          seconds a request may wait for a work slot (default 20)
  III_TIMEOUT                per-attempt timeout in seconds (default 300)
  III_MAX_PARALLEL           concurrent CLI attempts (default 4)
  III_DISABLED=1             disable the III engine
  III_MODELS_URL             feed used for the dynamic free-model catalog
  III_MODELS_TTL             catalog freshness in seconds (default 1800)
  III_STRICT_MODELS=1        reject unknown model names instead of falling back
  III_RELAY_TOKEN            require Authorization: Bearer <token> on relay /v1/*
  III_RELAY_MONITOR_S        relay health monitor / sync interval (default 300)
  III_SYNC_NINE_ROUTER=1     keep the 9Router combo in sync with the catalog
  NINEROUTER_DB, NINEROUTER_COMBO, NINEROUTER_PREFIX  9Router sync target

Files:
  home      {home_dir()}
  store     {store_dir()}
  logs      {logs_dir()}
  proxies   {proxies_file()}
"""


def _err(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def cmd_models(args: list[str]) -> int:
    ensure_home()
    if args and args[0] in ("refresh", "--refresh"):
        from .farmer import refresh_catalog
        from .vault import Pool

        import asyncio

        cf_ids: list[str] = []
        try:
            cf_ids = asyncio.run(refresh_catalog(Pool(), Catalog()))
        except Exception:
            cf_ids = []
        if cf_ids:
            print(f"catalog refreshed: {len(cf_ids)} model(s) reported upstream")
        try:
            from .iii import IiiCatalog

            iii_catalog = IiiCatalog()
            if asyncio.run(iii_catalog.refresh(force=True)):
                print(f"iii catalog refreshed: {len(iii_catalog.models())} free model(s)")
            else:
                print(f"iii catalog refresh failed: {iii_catalog.last_refresh_error or 'no answer'}")
        except Exception as exc:
            print(f"iii catalog refresh failed: {exc.__class__.__name__}")
        if not cf_ids:
            # A failed Cloudflare refresh is fine as long as the III feed worked.
            pass
    cfg = Config.load()
    catalog = Catalog()
    offers = catalog.load()
    for combo in cfg.combos:
        print(f"{combo_public_name(combo)}: {', '.join(combo.models)}")
    enabled = list(cfg.models) if cfg.models else list(offers.keys())
    for name in enabled:
        offer = offers.get(name)
        if offer is not None:
            print(f"{name}  ->  {offer.raw}")
    try:
        from .iii import IiiCatalog, IiiConfig, canonical_iii

        iii_cfg = IiiConfig.load()
        if iii_cfg.effective_enabled:
            for model in IiiCatalog().models():
                print(f"{canonical_iii(model.id)}  ->  opencode/{model.id}")
    except Exception:
        pass
    return 0


def cmd_combo(args: list[str]) -> int:
    cfg = Config.load()
    if not args:
        if not cfg.combos:
            print("no combos — 'gretong combo add NAME MODEL...' to create one")
            return 0
        for combo in cfg.combos:
            print(f"{combo_public_name(combo)}: {', '.join(combo.models)}")
        return 0
    action = args[0]
    if action in ("list", "ls"):
        return cmd_combo([])
    if action not in ("add", "set", "rm", "remove"):
        return _err(f"unknown combo action: {action} (use add, set or rm)")
    if len(args) < 2:
        return _err(f"usage: gretong combo {action} NAME MODEL...")
    name = args[1].strip().removeprefix("@grt/")
    existing = cfg.combo(name)
    if action == "rm" or action == "remove":
        if existing is None:
            return _err(f"no combo {name}")
        cfg.combos = [c for c in cfg.combos if c.name != name]
        cfg.save()
        print(f"combo {name} removed")
        return 0
    raw_models: list[str] = []
    rotate = existing.rotate if existing else True
    sticky = existing.sticky if existing else 1
    i = 2
    while i < len(args):
        token = args[i]
        if token == "--no-rotate":
            rotate = False
        elif token == "--rotate":
            rotate = True
        elif token == "--sticky" and i + 1 < len(args):
            try:
                sticky = max(1, int(args[i + 1]))
                i += 1
            except ValueError:
                return _err("--sticky needs a positive integer")
        elif token.startswith("--"):
            return _err(f"unknown option for combo: {token}")
        else:
            raw_models.append(token)
        i += 1
    if not raw_models:
        return _err("a combo needs at least one model")
    models = clean_model_inputs(raw_models)
    if action == "add":
        if existing is not None:
            return _err(f"combo {name} already exists")
        cfg.combos.append(Combo(name=name, models=models, rotate=rotate, sticky=sticky))
        cfg.save()
        print(f"combo {name} created")
        return 0
    # set
    if existing is None:
        return _err(f"no combo {name}")
    existing.models = models
    existing.rotate = rotate
    existing.sticky = sticky
    cfg.save()
    print(f"combo {name} updated")
    return 0


def cmd_doctor(args: list[str]) -> int:
    from .egress import Egress, route_summary
    from .service import port_free, running_pid
    from .vault import Pool

    ensure_home()
    cfg = Config.load()
    free = port_free(cfg.port)
    state = "free" if free else ("in use by gretong" if running_pid() else "in use")
    print(f"port {cfg.port}: {state}")
    print(f"models known: {Catalog().known_count()}")
    print(f"farming: {'on' if cfg.farming_enabled else 'off'}")
    pool = Pool()
    if pool.vault.exists():
        print(f"pool: present ({pool.vault.size()} bytes)")
    else:
        print("pool: absent")
    routes = Egress().load_routes()
    print(f"routes: {len(routes)}")
    print(f"routes: {route_summary(routes)}")
    try:
        from .iii import IiiCatalog, IiiConfig

        icfg = IiiConfig.load()
        icat = IiiCatalog()
        desc = icat.describe()
        print(
            f"iii: {'on' if icfg.effective_enabled else 'off'}  "
            f"cli: {'found' if icfg.cli_exists else 'missing'}  "
            f"models: {desc.get('count', 0)} ({desc.get('source', 'none')})  "
            f"exits: {len(icfg.exits)}"
        )
    except Exception as exc:
        print(f"iii: error ({exc.__class__.__name__})")
    print(f"logs: {logs_dir()}")
    print(f"diag: {logs_dir() / ('diag-' + time.strftime('%Y-%m-%d') + '.log')}")
    return 0


def _render_panel(snapshot: dict) -> str:
    pool = snapshot.get("pool") or {}
    lines = [
        f"gretong {snapshot.get('version')}  ·  {'running' if snapshot.get('running') else 'stopped'} on port {snapshot.get('port')}",
        f"api       http://127.0.0.1:{snapshot.get('port')}/v1",
        f"farming   {'on' if snapshot.get('farming_enabled') else 'off'}   target {snapshot.get('target', 4) if 'target' in snapshot else 4}",
        f"pool      {pool.get('healthy', 0)} healthy / {pool.get('total', 0)} total  ({pool.get('parked', 0)} parked, {pool.get('burned', 0)} burned)",
        f"models    {snapshot.get('models_known', 0)} known, {snapshot.get('models_enabled', 0) or 'all'} enabled",
        f"prompts   caveman={snapshot.get('caveman')} rtk={'on' if snapshot.get('rtk') else 'off'} ponytail={snapshot.get('ponytail')}",
        f"routes    {snapshot.get('routes', 0)} — {snapshot.get('routes_detail', '')}",
    ]
    iii = snapshot.get("iii") or {}
    if iii:
        lines.append(
            f"iii       {'on' if iii.get('enabled') else 'off'} — {iii.get('models', 0)} live model(s), "
            f"cli {'found' if iii.get('cli_exists') else 'missing'}, {iii.get('exits_total', 0)} exit route(s)"
        )
    combos = snapshot.get("combos") or []
    if combos:
        lines.append("combos")
        for name, models, rotate, sticky in combos:
            mode = f"rotate every {sticky}" if rotate else "fixed order"
            lines.append(f"  @grt/{name}  {', '.join(models)}  ({mode})")
    lines.append(f"home      {snapshot.get('home')}")
    lines.append("Ctrl+C to leave the panel (the service keeps running)")
    return "\n".join(lines)


def cmd_panel(args: list[str]) -> int:
    from .service import panel_snapshot

    interactive = sys.stdout.isatty() and "--once" not in args
    try:
        if not interactive:
            print(_render_panel(panel_snapshot()))
            return 0
        while True:
            snap = panel_snapshot()
            snap["target"] = panel_snapshot_target()
            sys.stdout.write("\x1b[2J\x1b[H" + _render_panel(snap) + "\n")
            sys.stdout.flush()
            time.sleep(2)
    except KeyboardInterrupt:
        print()
        return 0


def panel_snapshot_target() -> int:
    try:
        from .farmer import TARGET_HEALTHY

        return TARGET_HEALTHY
    except Exception:
        return 4


def cmd_pool(args: list[str]) -> int:
    from .farmer import refresh_catalog
    from .vault import Account, Pool

    pool = Pool()
    pool.ensure_file()
    action = args[0] if args else "list"
    if action in ("list", "ls"):
        accounts = pool.accounts()
        if not accounts:
            print("pool is empty")
            return 0
        now = time.time()
        for acc in accounts:
            state = acc.state
            if state == "parked" and acc.until and acc.until <= now:
                state = "healthy (cooldown over)"
            error = (acc.last_error or "").replace("\n", " ").strip()
            detail = f"  error={error[:80]}" if error else ""
            print(f"{acc.id}  {acc.email or '-'}  account={acc.account_id or '-'}  uses={acc.uses}  {state}{detail}".rstrip())
        return 0
    if action == "add":
        opts: dict[str, str] = {}
        i = 1
        while i < len(args):
            if args[i].startswith("--") and i + 1 < len(args):
                opts[args[i][2:].replace("-", "_")] = args[i + 1]
                i += 2
            else:
                i += 1
        token = opts.get("token", "")
        account_id = opts.get("account_id", "")
        if not token or not account_id:
            return _err("usage: gretong pool add --token cfut_... --account-id <id> [--email a@b] [--password ...]")
        acc = Account(email=opts.get("email", ""), password=opts.get("password", ""), api_token=token, account_id=account_id, source="manual")
        pool.add(acc)
        print(f"account added: {acc.id}")
        return 0
    if action in ("rm", "remove"):
        if len(args) < 2:
            return _err("usage: gretong pool rm ACCOUNT_ID")
        ok = pool.remove(args[1])
        if not ok:
            return _err(f"no account {args[1]}")
        print("account removed")
        return 0
    if action in ("requeue", "unburn", "restore"):
        target = args[1].strip() if len(args) > 1 else ""
        if not target:
            return _err("usage: gretong pool requeue ACCOUNT_ID | --burned")
        if target in ("--burned", "burned"):
            count = pool.requeue(burned_only=True)
            print(f"requeued {count} burned account(s)")
            return 0
        count = pool.requeue(target)
        if not count:
            return _err(f"no parked/burned account {target} (or already healthy)")
        print("account requeued")
        return 0
    if action == "refresh":
        import asyncio

        ids = asyncio.run(refresh_catalog(pool, Catalog()))
        if not ids:
            return _err("gretong: could not refresh the model catalog (add an account first)")
        print(f"catalog refreshed: {len(ids)} model(s)")
        return 0
    return _err(f"unknown pool action: {action} (use list, add, rm, requeue or refresh)")


def cmd_farm(args: list[str]) -> int:
    import asyncio

    from .farmer import Farmer

    async def _run() -> int:
        farmer = Farmer()
        if args and args[0] in ("once", "run"):
            result = await farmer.run_once()
            if result.ok and result.account:
                print(f"account farmed: {result.account.email or result.account.id}")
                return 0
            print(f"farm failed: {result.reason}")
            return 1
        print("farming in the foreground — Ctrl+C to stop")
        try:
            await farmer.run_forever()
        except KeyboardInterrupt:
            farmer.stop()
        return 0

    return asyncio.run(_run())


def cmd_serve(args: list[str]) -> int:
    from .service import serve_forever

    port = None
    i = 0
    while i < len(args):
        if args[i] == "--port" and i + 1 < len(args):
            try:
                port = int(args[i + 1])
            except ValueError:
                return _err("--port needs a number")
            i += 2
        elif args[i].startswith("--port="):
            try:
                port = int(args[i].split("=", 1)[1])
            except ValueError:
                return _err("--port needs a number")
            i += 1
        else:
            return _err(f"unknown option: {args[i]}")
    return serve_forever(port)


def _take_port(args: list[str]) -> tuple[int | None, list[str]]:
    port = None
    rest: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--port" and i + 1 < len(args):
            try:
                port = int(args[i + 1])
            except ValueError:
                pass
            i += 2
        elif args[i].startswith("--port="):
            try:
                port = int(args[i].split("=", 1)[1])
            except ValueError:
                pass
            i += 1
        else:
            rest.append(args[i])
            i += 1
    return port, rest


def cmd_iii(args: list[str]) -> int:
    import asyncio

    from .iii import IiiCatalog, IiiConfig, IiiEngine, _parse_exit_weights, canonical_iii

    ensure_home()
    action = args[0] if args else "status"
    if action in ("on", "enable"):
        cfg = IiiConfig.load()
        cfg.enabled = True
        cfg.save()
        print("iii: on")
        return 0
    if action in ("off", "disable"):
        cfg = IiiConfig.load()
        cfg.enabled = False
        cfg.save()
        print("iii: off")
        return 0
    if action == "config":
        print(json.dumps(IiiConfig.load().to_dict(), indent=2))
        return 0
    if action == "set":
        if len(args) < 3:
            return _err("usage: gretong iii set KEY VALUE")
        key, value = args[1].strip(), args[2].strip()
        cfg = IiiConfig.load()
        string_keys = {
            "cli", "profile", "work", "default_model", "models_url",
            "relay_token", "nine_router_db", "nine_router_combo", "nine_router_prefix",
            "exit_file", "fallback_base_url", "fallback_model", "fallback_token",
            "transport", "direct_user_agent", "rotate_script",
            "exit_policy", "curl_impersonate", "curl_impersonate_target",
            "double_layer_script", "tor_socks_url", "tor_control_url",
        }
        int_keys = {
            "timeout_s", "max_parallel", "max_queue", "rotate_max_per_request",
            "hedge_parallel_attempts",
        }
        float_keys = {
            "direct_cooldown_s", "exit_cooldown_s", "models_ttl_s",
            "cli_probe_timeout_s", "monitor_interval_s", "queue_timeout_s",
            "limit_cooldown_s", "fallback_timeout_s",
            "rotate_timeout_s", "rotate_min_interval_s",
            "limit_retry_window_s", "limit_retry_interval_s",
            "ip_fallback_min_interval_s", "ip_fallback_timeout_s",
        }
        bool_keys = {
            "direct_first", "verify_cli_models", "strict_models",
            "sync_nine_router", "persist_state", "fallback_first",
            "include_warp", "include_tor", "include_usque", "auto_egress",
            "include_ip_fallbacks", "rotate_on_limit", "rotate_headers",
        }
        list_keys = {
            "exits", "pinned_models", "exclude_models", "fallback_models",
            "curl_impersonate_targets", "usque_exits",
            "ip_fallback_providers", "ip_fallback_exits",
        }
        try:
            if key in string_keys:
                setattr(cfg, key, value)
            elif key == "exit_weights":
                parsed = _parse_exit_weights(value)
                if not parsed and value.strip() not in ("", "{}"):
                    return _err(f"invalid value for {key}: {value}")
                cfg.exit_weights = parsed
            elif key in int_keys:
                setattr(cfg, key, int(value))
            elif key in float_keys:
                setattr(cfg, key, float(value))
            elif key in bool_keys:
                setattr(cfg, key, value.strip().lower() not in ("0", "false", "no", "off", ""))
            elif key in list_keys:
                setattr(cfg, key, [v.strip() for v in value.split(",") if v.strip()])
            elif key == "enabled":
                cfg.enabled = None if value.lower() in ("auto", "default") else value.lower() not in ("0", "false", "no", "off")
            else:
                return _err(f"unknown iii setting: {key}")
        except ValueError:
            return _err(f"invalid value for {key}: {value}")
        cfg.save()
        print(f"iii {key} set")
        return 0
    if action == "models":
        catalog = IiiCatalog()

        async def _load_models() -> None:
            if "--refresh" in args[1:]:
                await catalog.refresh(force=True)
            else:
                await catalog.ensure_loaded()

        asyncio.run(_load_models())
        desc = catalog.describe()
        models = catalog.models()
        print(f"iii models: {len(models)} ({desc.get('source')}, age {desc.get('age_s')}s)")
        for model in models:
            api = ",".join(model.apis) or "-"
            print(f"{canonical_iii(model.id)}  ->  opencode/{model.id}  [{api}]")
        return 0
    if action == "refresh":
        catalog = IiiCatalog()
        ok = asyncio.run(catalog.refresh(force=True))
        if not ok:
            return _err(f"gretong: could not refresh the III catalog: {catalog.last_refresh_error or 'no answer'}")
        desc = catalog.describe()
        print(f"iii catalog refreshed: {desc.get('count', 0)} free model(s) from {desc.get('source')}")
        return 0
    if action == "test":
        model = None
        proxy = None
        rest = args[1:]
        i = 0
        if rest and not rest[0].startswith("--"):
            model = rest[0]
            i = 1
        while i < len(rest):
            if rest[i] == "--proxy" and i + 1 < len(rest):
                proxy = rest[i + 1]
                i += 2
            else:
                return _err(f"unknown option: {rest[i]}")
        engine = IiiEngine(IiiCatalog())
        result = asyncio.run(engine.test(model, proxy))
        if result.get("ok"):
            text = str(result.get("text") or "").strip()
            print(f"ok: {text}  model={result.get('model')} route={result.get('proxy') or 'direct'} took={result.get('duration_s')}s")
            return 0
        print(f"failed: {result.get('error') or 'no answer'}  model={result.get('model')} route={result.get('proxy') or 'direct'} took={result.get('duration_s')}s")
        return 1
    if action not in ("status", "show"):
        return _err(f"unknown iii action: {action} (use status, models, refresh, test, on, off, config, set)")
    cfg = IiiConfig.load()
    catalog = IiiCatalog()
    engine = IiiEngine(catalog)

    async def _gather_status() -> dict:

        await catalog.ensure_loaded()
        return await engine.health()

    health = asyncio.run(_gather_status())
    desc = catalog.describe()
    print(f"iii        {'on' if cfg.effective_enabled else 'off'}  (cli: {cfg.cli or '-'} {'found' if cfg.cli_exists else 'missing'})")
    print(f"profile    {cfg.profile}")
    print(f"work       {cfg.work}")
    age = desc.get("age_s")
    print(f"models     {desc.get('count', 0)} live — source {desc.get('source')}, age {age if age is not None else '-'}s, stale {'yes' if desc.get('stale') else 'no'}")
    exits = ", ".join(f"{e.get('url')} {'up' if e.get('up') else 'down'}" for e in health.get("exits", [])) or "none"
    print(f"exits      {exits}")
    pool = health.get("exit_pool") or {}
    identity = health.get("identity") or {}
    retry = health.get("limit_retry") or {}
    print(
        f"egress     policy={pool.get('policy', cfg.exit_policy)} "
        f"curl_impersonate={identity.get('curl_impersonate') or 'off'} "
        f"limit_retry={retry.get('window_s', cfg.limit_retry_window_s):g}s/{retry.get('interval_s', cfg.limit_retry_interval_s):g}s"
    )
    print(f"limits     parallel {cfg.max_parallel}, timeout {cfg.timeout_s}s, direct_first {'on' if cfg.direct_first else 'off'}")
    sync_text = (
        f"sync_9router={'on' if cfg.sync_nine_router else 'off'} combo={cfg.nine_router_combo} "
        f"prefix={cfg.nine_router_prefix}"
    )
    print(f"relay      auth={'on' if cfg.relay_token else 'off'} monitor={cfg.monitor_interval_s:.0f}s {sync_text}")
    cooldowns = health.get("cooldowns") or {}
    if cooldowns:
        text = ", ".join(f"{k} {v.get('seconds_remaining')}s ({v.get('reason', '')})" for k, v in cooldowns.items())
    else:
        text = "none"
    print(f"cooldowns  {text}")
    stats = health.get("stats") or {}
    print(f"stats      requests={stats.get('requests', 0)} ok={stats.get('ok', 0)} failed={stats.get('failed', 0)} attempts={stats.get('attempts', 0)}")
    for model in catalog.models():
        print(f"  {canonical_iii(model.id)}  ({model.name or model.id})")
    return 0


def _relay_sync_nine_router(args: list[str]) -> int:
    import asyncio

    from .iii import IiiCatalog, IiiConfig
    from .relay import (
        default_9router_db,
        fetch_relay_model_ids,
        sync_nine_router_combo,
    )

    cfg = IiiConfig.load()
    db_arg = ""
    combo = cfg.nine_router_combo
    prefix = cfg.nine_router_prefix
    url = ""
    token = cfg.relay_token
    from_relay = False
    dry_run = False
    i = 0
    while i < len(args):
        token_arg = args[i]
        if token_arg in ("--db", "--combo", "--prefix", "--token") and i + 1 < len(args):
            value = args[i + 1]
            i += 2
            if token_arg == "--db":
                db_arg = value
            elif token_arg == "--combo":
                combo = value
            elif token_arg == "--prefix":
                prefix = value.rstrip("/")
            else:
                token = value
            continue
        if token_arg == "--from-relay" and i + 1 < len(args) and not args[i + 1].startswith("--"):
            from_relay = True
            url = args[i + 1]
            i += 2
            continue
        if token_arg.startswith("--db="):
            db_arg = token_arg.split("=", 1)[1]
        elif token_arg.startswith("--combo="):
            combo = token_arg.split("=", 1)[1]
        elif token_arg.startswith("--prefix="):
            prefix = token_arg.split("=", 1)[1].rstrip("/")
        elif token_arg.startswith("--token="):
            token = token_arg.split("=", 1)[1]
        elif token_arg.startswith("--from-relay="):
            from_relay = True
            url = token_arg.split("=", 1)[1]
        elif token_arg == "--from-relay":
            from_relay = True
        elif token_arg == "--url" or token_arg.startswith("--url="):
            return _err("use --from-relay URL (or --from-relay=URL)")
        elif token_arg == "--dry-run":
            dry_run = True
        else:
            return _err(f"unknown option for sync-nine-router: {token_arg}")
        i += 1
    if not combo or not prefix:
        return _err("combo and prefix must not be empty")
    db = default_9router_db(db_arg or cfg.nine_router_db)
    if db is None:
        return _err("9Router database not found (use --db PATH)")

    default_id = ""
    if from_relay:
        target = url or "http://127.0.0.1:30200/v1/models"
        try:
            ids = fetch_relay_model_ids(target, token=token)
        except Exception as exc:
            return _err(f"could not read models from {target}: {exc}")
        try:
            preferred = IiiCatalog().default_id() or ""
        except Exception:
            preferred = ""
        default_id = preferred if preferred in ids else (ids[0] if ids else "")
        source = target
    else:
        catalog = IiiCatalog()
        ok = False
        try:
            ok = asyncio.run(catalog.refresh(force=True))
        except Exception as exc:
            return _err(f"could not refresh the III catalog: {exc}")
        cache = catalog.load_cache()
        if not ok and not (isinstance(cache.get("models"), list) and cache.get("models")):
            return _err(f"III catalog unavailable: {catalog.last_refresh_error or 'no answer'}")
        ids = catalog.ids()
        default_id = catalog.default_id() or ""
        source = "live III catalog"
    if not ids:
        return _err("no III models available to sync")

    try:
        result = sync_nine_router_combo(
            db, ids, combo_name=combo, prefix=prefix,
            default_model=default_id, dry_run=dry_run,
        )
    except Exception as exc:
        return _err(f"sync failed: {exc}")
    old = result.get("old") or []
    new = result.get("new") or []
    if dry_run:
        print(f"dry-run: 9Router combo {combo!r} in {result.get('db')}: {len(old)} -> {len(new)} model(s) (source: {source})")
        return 0
    if result.get("changed"):
        print(f"9Router combo {combo!r} synced: {len(old)} -> {len(new)} model(s) from {source}")
    else:
        print(f"9Router combo {combo!r} already had {len(new)} live model(s)")
    if result.get("backup"):
        print(f"backup: {result['backup']}")
    if result.get("connections_updated"):
        print(f"provider connection defaultModel updated: {default_id} ({result['connections_updated']})")
    for name in new:
        print(f"  {name}")
    return 0


def cmd_relay(args: list[str]) -> int:
    from .paths import store_dir
    from .service import _kill_tree, _spawn_detached, _wait_port, pid_alive, port_free

    ensure_home()
    if args and args[0] in ("sync-nine-router", "sync-9router", "sync"):
        return _relay_sync_nine_router(args[1:])
    action = args[0] if args and args[0] in ("start", "stop", "status") else None
    pid_path = store_dir() / "relay.pid"
    meta_path = store_dir() / "relay.json"

    def _read_pid() -> int | None:
        try:
            return int(pid_path.read_text(encoding="utf-8").strip())
        except Exception:
            return None

    def _running() -> int | None:
        pid = _read_pid()
        return pid if pid and pid_alive(pid) else None

    def _meta_port() -> int:
        try:
            return int(json.loads(meta_path.read_text(encoding="utf-8")).get("port", 30200))
        except Exception:
            return 30200

    if action == "stop":
        pid = _running()
        if not pid:
            try:
                pid_path.unlink()
            except OSError:
                pass
            print("relay: not running")
            return 0
        _kill_tree(pid)
        for _ in range(25):
            if not pid_alive(pid):
                break
            time.sleep(0.1)
        try:
            pid_path.unlink()
        except OSError:
            pass
        print("relay stopped")
        return 0
    if action == "status":
        pid = _running()
        if not pid:
            print("relay: not running")
            return 1
        port = _meta_port()
        print(f"relay: running on port {port} (pid {pid})")
        print(f"api: http://127.0.0.1:{port}/v1")
        return 0
    if action == "start":
        port = int(os.environ.get("III_RELAY_PORT", "30200"))
        host = os.environ.get("III_RELAY_HOST", "127.0.0.1")
        rest = args[1:]
        i = 0
        while i < len(rest):
            if rest[i] == "--port" and i + 1 < len(rest):
                try:
                    port = int(rest[i + 1])
                except ValueError:
                    return _err("--port needs a number")
                i += 2
            elif rest[i].startswith("--port="):
                try:
                    port = int(rest[i].split("=", 1)[1])
                except ValueError:
                    return _err("--port needs a number")
                i += 1
            elif rest[i] == "--host" and i + 1 < len(rest):
                host = rest[i + 1]
                i += 2
            elif rest[i].startswith("--host="):
                host = rest[i].split("=", 1)[1]
                i += 1
            else:
                return _err(f"unknown option: {rest[i]}")
        existing = _running()
        if existing:
            print(f"relay: already running on port {_meta_port()} (pid {existing})")
            print(f"api: http://127.0.0.1:{_meta_port()}/v1")
            return 0
        if not port_free(port):
            print(f"relay: port {port} is already in use", file=sys.stderr)
            return 1
        out_path = logs_dir() / "relay.out"
        try:
            out_path.write_text("", encoding="utf-8")
        except OSError:
            pass
        cmd = self_command("relay", "--port", str(port), "--host", host)
        proc = _spawn_detached(cmd, out_path)
        if not _wait_port(port, proc, timeout=25):
            tail = ""
            try:
                tail = out_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[-1]
            except Exception:
                pass
            print("relay: failed to start" + (f": {tail}" if tail else ""), file=sys.stderr)
            return 1
        pid_path.write_text(str(proc.pid), encoding="utf-8")
        meta_path.write_text(json.dumps({"port": port, "host": host, "pid": proc.pid}), encoding="utf-8")
        print(f"relay: started on port {port}")
        print(f"api: http://{host}:{port}/v1")
        return 0
    from .relay import main as relay_main

    return relay_main(args)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    ensure_home()
    if not args:
        from .service import start

        code = start(quiet=True)
        if code != 0:
            return code
        return cmd_panel([])
    head, tail = args[0], args[1:]
    if head in ("-h", "--help", "help"):
        print(HELP)
        return 0
    if head in ("-V", "--version", "version"):
        print(f"gretong {__version__}")
        return 0
    if head == "serve":
        return cmd_serve(tail)
    if head == "start":
        from .service import start

        port, rest = _take_port(tail)
        if rest:
            return _err(f"unknown option: {rest[0]}")
        return start(port)
    if head == "stop":
        from .service import stop

        return stop()
    if head == "restart":
        from .service import running_pid, start, stop

        was_running = running_pid() is not None
        if was_running:
            stop(quiet=True)
        port, _rest = _take_port(tail)
        return start(port)
    if head == "status":
        from .service import status

        port, _rest = _take_port(tail)
        return status(port)
    if head == "models":
        return cmd_models(tail)
    if head == "combo":
        return cmd_combo(tail)
    if head == "doctor":
        return cmd_doctor(tail)
    if head == "panel":
        return cmd_panel(tail)
    if head == "update":
        from .update import run_update

        return run_update(check_only="--check" in tail)
    if head == "pool":
        return cmd_pool(tail)
    if head == "farm":
        return cmd_farm(tail)
    if head == "iii":
        return cmd_iii(tail)
    if head == "relay":
        return cmd_relay(tail)
    return _err(f"unknown command: {head}\n\n{HELP}")
