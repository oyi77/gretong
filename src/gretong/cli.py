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
from .paths import ensure_home, home_dir, logs_dir, proxies_file, store_dir, update_file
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

Combo options:
  --no-rotate                always start from the first model
  --sticky N                 keep each model for N requests before rotating

Environment:
  GRETONG_HOME               home directory (default: ~/.gretong)
  GRETONG_PROXIES            comma-separated proxy URLs for farming
  GRETONG_BROWSER            path to chrome / edge / brave / chromium
  GRETONG_UA_VANILLA         use a vanilla Chrome user agent
  GRETONG_ROTATE_SCRIPT      script that rotates WARP endpoints
  GRETONG_UPSTREAM_BASE      override the inference API base URL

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

        ids = refresh_catalog(Pool(), Catalog())
        if not ids:
            return _err("gretong: could not refresh the model catalog")
        print(f"catalog refreshed: {len(ids)} model(s) reported upstream")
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
            model = getattr(acc, "raw", "") or ""
            print(f"{acc.id}  {acc.email or '-'}  account={acc.account_id or '-'}  uses={acc.uses}  {state}  {model}".rstrip())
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
    if action == "refresh":
        ids = refresh_catalog(pool, Catalog())
        if not ids:
            return _err("gretong: could not refresh the model catalog (add an account first)")
        print(f"catalog refreshed: {len(ids)} model(s)")
        return 0
    return _err(f"unknown pool action: {action} (use list, add, rm or refresh)")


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
    return _err(f"unknown command: {head}\n\n{HELP}")
