"""Process lifecycle: serve, start, stop, status, pid tracking."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .config import Config
from .paths import ensure_home, home_dir, logs_dir, pid_file, update_file


def read_pid() -> int | None:
    path = pid_file()
    try:
        text = path.read_text(encoding="utf-8").strip()
        return int(text) if text else None
    except Exception:
        return None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return int(code.value) == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def running_pid() -> int | None:
    pid = read_pid()
    if pid and pid_alive(pid):
        return pid
    return None


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        return sock.connect_ex((host, int(port))) != 0
    except Exception:
        return True
    finally:
        sock.close()


def _pid_path() -> Path:
    return pid_file()


def write_pid(pid: int | None = None) -> None:
    ensure_home()
    _pid_path().write_text(str(pid if pid is not None else os.getpid()), encoding="utf-8")


def clear_pid() -> None:
    try:
        _pid_path().unlink()
    except OSError:
        pass


# ------------------------------------------------------------------- serve
def serve_forever(port: int | None = None, host: str = "127.0.0.1") -> int:
    """Run the gateway in the foreground until interrupted."""
    from aiohttp import web

    from .server import create_app
    from .update import refresh_update_cache_async

    ensure_home()
    cfg = Config.load()
    if port is not None:
        cfg.port = int(port)
        cfg.save()
    logs_dir().mkdir(parents=True, exist_ok=True)
    write_pid()

    async def _run() -> None:
        app = create_app(cfg)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host, cfg.port)
        try:
            await site.start()
        except OSError as exc:
            print(f"gretong: cannot listen on port {cfg.port}: {exc}", file=sys.stderr, flush=True)
            raise SystemExit(1)
        print(f"gretong: started on port {cfg.port}, farming {'on' if cfg.farming_enabled else 'off'}", flush=True)
        print(f"api: http://{host}:{cfg.port}/v1", flush=True)
        update_task = asyncio.create_task(refresh_update_cache_async())
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        try:
            await stop_event.wait()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            update_task.cancel()
            await runner.cleanup()

    supervisor = None
    try:
        from .egress_supervisor import EgressSupervisor

        supervisor = EgressSupervisor()
        try:
            supervisor.start()
        except Exception:
            pass
    except Exception:
        supervisor = None
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass
    finally:
        if supervisor is not None:
            try:
                supervisor.stop()
            except Exception:
                pass
        clear_pid()
    return 0


# ------------------------------------------------------------------- start
def _spawn_detached(args: list[str], out_path: Path) -> subprocess.Popen[bytes]:
    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")
    # Make sure the package is importable even when running from a source checkout.
    src = Path(__file__).resolve().parents[1]
    existing = env.get("PYTHONPATH", "")
    if str(src) not in existing.split(os.pathsep):
        env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out = open(out_path, "ab")
    kwargs: dict[str, object] = {"stdout": out, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "env": env, "close_fds": True}
    if sys.platform.startswith("win"):
        flags = 0
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(args, **kwargs)
    finally:
        out.close()


def _wait_port(port: int, proc: subprocess.Popen[bytes] | None = None, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        if not port_free(port):
            return True
        time.sleep(0.15)
    return False


def start(port: int | None = None, quiet: bool = False) -> int:
    ensure_home()
    cfg = Config.load()
    if port is not None:
        cfg.port = int(port)
        cfg.save()
    existing = running_pid()
    if existing:
        if not quiet:
            print(f"gretong: already running on port {cfg.port}")
            print(f"api: http://127.0.0.1:{cfg.port}/v1")
        return 0
    if not port_free(cfg.port):
        print(f"gretong: port {cfg.port} is already in use", file=sys.stderr)
        return 1
    out_path = logs_dir() / "serve.out"
    try:
        out_path.write_text("", encoding="utf-8")
    except OSError:
        pass
    cmd = [sys.executable, "-m", "gretong", "serve", "--port", str(cfg.port)]
    proc = _spawn_detached(cmd, out_path)
    if not _wait_port(cfg.port, proc):
        tail = ""
        try:
            tail = out_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[-1]
        except Exception:
            pass
        print("gretong: failed to start" + (f": {tail}" if tail else ""), file=sys.stderr)
        return 1
    write_pid(proc.pid)
    if not quiet:
        cfg = Config.load()
        print(f"gretong: started on port {cfg.port}, farming {'on' if cfg.farming_enabled else 'off'}")
        print(f"api: http://127.0.0.1:{cfg.port}/v1")
    return 0


# -------------------------------------------------------------------- stop
def _kill_tree(pid: int) -> None:
    if sys.platform.startswith("win"):
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            return
        except Exception:
            pass
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not pid_alive(pid):
                return
            time.sleep(0.2)
        os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def stop(quiet: bool = False) -> int:
    pid = read_pid()
    if not pid or not pid_alive(pid):
        clear_pid()
        if not quiet:
            print("gretong: not running")
        return 0
    _kill_tree(pid)
    for _ in range(25):
        if not pid_alive(pid):
            break
        time.sleep(0.1)
    clear_pid()
    if not quiet:
        print("stopped")
    return 0


def status(port: int | None = None) -> int:
    cfg = Config.load()
    pid = running_pid()
    if pid:
        actual_port = port if port is not None else cfg.port
        print(f"gretong: running on port {actual_port} (pid {pid})")
        print(f"api: http://127.0.0.1:{actual_port}/v1")
        return 0
    print("gretong: not running")
    return 1


# --------------------------------------------------------------- panel data
def panel_snapshot() -> dict[str, object]:
    from .catalog import Catalog
    from .egress import Egress, route_summary
    from .farmer import SlotStore
    from .upstream import Upstream
    from .vault import Pool

    cfg = Config.load()
    pool = Pool()
    catalog = Catalog()
    egress = Egress()
    stats = pool.stats()
    routes = egress.load_routes()
    iii_info: dict[str, object] = {}
    try:
        from .iii import IiiCatalog, IiiConfig

        iii_cfg = IiiConfig.load()
        iii_info = {
            "enabled": iii_cfg.effective_enabled,
            "cli_exists": iii_cfg.cli_exists,
            "models": IiiCatalog().describe().get("count", 0),
            "exits_total": len(iii_cfg.exits),
        }
    except Exception:
        iii_info = {}
    return {
        "version": __version__,
        "port": cfg.port,
        "running": running_pid() is not None,
        "farming_enabled": cfg.farming_enabled,
        "caveman": cfg.caveman,
        "rtk": cfg.rtk,
        "ponytail": cfg.ponytail,
        "models_known": catalog.known_count(),
        "models_enabled": len(cfg.models),
        "combos": [(c.name, c.models, c.rotate, c.sticky) for c in cfg.combos],
        "pool": stats,
        "pool_size": pool.vault.size() if hasattr(pool, "vault") else 0,
        "routes": len(routes),
        "routes_detail": route_summary(routes),
        "iii": iii_info,
        "slots": SlotStore().load(),
        "home": str(home_dir()),
        "logs": str(logs_dir()),
    }
