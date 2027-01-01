"""Chromium automation over the DevTools protocol.

Gretong drives a real Chrome/Edge/Brave under a per-slot user-data dir and
talks to it exclusively through the CDP websocket:

    Browser:  /json/version -> webSocketDebuggerUrl
    Target.createTarget / Target.attachToTarget(flatten=True)
    Page.enable, Runtime.enable, Network.enable
    Page.navigate, Runtime.evaluate, Network.getResponseBody, ...

No Selenium/Playwright dependency is required.  Chromium runs headless
(``--headless=new``) by default so the background farmer never opens windows on
the desktop; set ``GRETONG_BROWSER_HEADFUL=1`` (or
``GRETONG_BROWSER_HEADLESS=0``) to watch a session when debugging a challenge.
The stealth init script disables ``AutomationControlled`` / navigator.webdriver
and records dashboard API traffic via a ``fetch``/XHR hook.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import websockets

from . import __version__

USER_AGENT = f"gretong/{__version__}"

LAUNCH_FLAGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-field-trial-config",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-back-forward-cache",
    "--disable-breakpad",
    "--disable-component-extensions-with-background-pages",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-dev-shm-usage",
    "--disable-extensions",
    "--disable-hang-monitor",
    "--disable-ipc-flooding-protection",
    "--disable-popup-blocking",
    "--disable-prompt-on-repost",
    "--disable-renderer-backgrounding",
    "--disable-search-engine-choice-screen",
    "--disable-stack-profiler",
    "--disable-sync",
    "--disable-infobars",
    "--allow-pre-commit-input",
    "--force-color-profile=srgb",
    "--metrics-recording-only",
    "--no-default-browser-check",
    "--no-first-run",
    "--no-service-autorun",
    "--password-store=basic",
    "--use-mock-keychain",
    "--unsafely-disable-devtools-self-xss-warnings",
    "--enable-unsafe-swiftshader",
    "--do-not-de-elevate",
    "--enable-features=CDPScreenshotNewSurface,SkipListAccountsWithoutGaiaCookies",
]

# Hooks injected before page scripts run.  They record JSON bodies of the
# sign-up / token endpoints so the farmer can pick up the request token,
# account id and API token without parsing the DOM.
STEALTH_JS = r"""
(() => {
  if (window.__grt) return;
  window.__grt = { calls: [], responses: [] };
  try {
    Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => undefined, configurable: true });
  } catch (e) {}
  const PREFIXES = ['/api/v4/user', '/api/v4/login', '/api/v4/system/bootstrap', '/api/v4/memberships',
                    '/profile/api-tokens', '/api/v4/accounts'];
  const origFetch = window.fetch;
  window.fetch = async function(input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const entry = { url, method: (init && init.method) || 'GET', body: null, at: Date.now() };
    try { if (init && typeof init.body === 'string') entry.body = init.body; } catch (e) {}
    window.__grt.calls.push(entry);
    const resp = await origFetch.apply(this, arguments);
    if (PREFIXES.some(p => url.indexOf(p) >= 0)) {
      try {
        const clone = resp.clone();
        const text = await clone.text();
        window.__grt.responses.push({ url, status: resp.status, body: text, at: Date.now() });
      } catch (e) {}
    }
    return resp;
  };
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url) {
    this.__grt = { url: String(url), method };
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function(body) {
    if (this.__grt) {
      const rec = this.__grt;
      rec.body = typeof body === 'string' ? body : null;
      window.__grt.calls.push(rec);
      this.addEventListener('load', () => {
        try {
          if (PREFIXES.some(p => rec.url.indexOf(p) >= 0))
            window.__grt.responses.push({ url: rec.url, status: this.status, body: this.responseText, at: Date.now() });
        } catch (e) {}
      });
    }
    return origSend.apply(this, arguments);
  };
})();
"""

SIGNUP_URL = os.environ.get("GRETONG_SIGNUP_URL", "https://dash.cloudflare.com/sign-up")
TOKENS_URL = os.environ.get("GRETONG_TOKENS_URL", "https://dash.cloudflare.com/profile/api-tokens")
LOGIN_URL = os.environ.get("GRETONG_LOGIN_URL", "https://dash.cloudflare.com/login")

# Workers AI permission groups on the Cloudflare dashboard API.
PERMISSION_GROUPS = {
    "workers_ai_read": "a92d2450e05d4e7bb7d0a64968f83d11",
    "workers_ai_write": "bacc64e0f6c34fc0883a1223f938a104",
}


class BrowserError(RuntimeError):
    pass


def find_browser() -> Path | None:
    """Locate a Chromium-based browser (env override first)."""
    env = os.environ.get("GRETONG_BROWSER", "").strip().strip('"')
    if env:
        p = Path(env)
        if p.exists():
            return p
    candidates: list[Path] = []
    if sys.platform.startswith("win"):
        roots = [os.environ.get("PROGRAMFILES", r"C:\Program Files"), os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), os.environ.get("LOCALAPPDATA", "")]
        rels = [
            r"Google\Chrome\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
            r"Chromium\Application\chrome.exe",
            r"Arc\Application\chrome.exe",
        ]
        for root in roots:
            if root:
                for rel in rels:
                    candidates.append(Path(root) / rel)
    elif sys.platform == "darwin":
        candidates += [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        ]
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    for c in candidates:
        if c.exists():
            return c
    return None


def _headless_enabled() -> bool:
    """Headless is the default; either env var can opt into a visible browser."""
    headful = os.environ.get("GRETONG_BROWSER_HEADFUL", "").strip().lower()
    if headful in ("1", "true", "yes", "on"):
        return False
    raw = os.environ.get("GRETONG_BROWSER_HEADLESS", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _normalize_proxy(proxy: str | None) -> str | None:
    raw = (proxy or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    lower = raw.lower()
    if lower.startswith("socks5h://") or lower.startswith("socks://"):
        raw = "socks5://" + raw.split("://", 1)[1]
    elif lower.startswith("socks4a://"):
        raw = "socks4://" + raw.split("://", 1)[1]
    return raw


def _browser_version(executable: Path | None) -> str:
    """Best-effort Chrome version for a vanilla UA (never ``HeadlessChrome``)."""
    env_version = os.environ.get("GRETONG_UA_VERSION", "").strip()
    if env_version:
        return env_version
    if executable is not None:
        try:
            # Chrome's Application dir keeps one numeric version directory per
            # installed build next to chrome.exe; pick the newest.
            found: list[tuple[int, ...]] = []
            for child in Path(executable).parent.iterdir():
                if child.is_dir() and re.fullmatch(r"\d+(?:\.\d+){1,3}", child.name):
                    found.append(tuple(int(part) for part in child.name.split(".")))
            if found:
                parts = list(max(found)) + [0, 0, 0, 0]
                return ".".join(str(part) for part in parts[:4])
        except OSError:
            pass
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform.startswith("win") else 0
            out = subprocess.run(
                [str(executable), "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=flags,
            )
            match = re.search(r"\d+\.\d+\.\d+\.\d+", f"{out.stdout or ''}\n{out.stderr or ''}")
            if match:
                return match.group(0)
        except Exception:
            pass
    return "131.0.0.0"


def vanilla_ua(chrome_version: str = "131.0.0.0", platform: str | None = None) -> str:
    """Regular Chrome UA string when GRETONG_UA_VANILLA is set."""
    if platform is None:
        if sys.platform.startswith("win"):
            platform = "Windows NT 10.0; Win64; x64"
        elif sys.platform == "darwin":
            platform = "Macintosh; Intel Mac OS X 10_15_7"
        else:
            platform = "X11; Linux x86_64"
    return f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36"


class CDP:
    """Minimal DevTools websocket client with flat session support."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self._ws: Any = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[dict[str, Any]], Awaitable[None] | None]] = []
        self._closed = False

    async def connect(self) -> None:
        self._ws = await websockets.connect(self.ws_url, max_size=None, ping_interval=None)
        self._reader_task = asyncio.create_task(self._reader())

    async def close(self) -> None:
        self._closed = True
        if self._reader_task:
            self._reader_task.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass

    def on_event(self, fn: Callable[[dict[str, Any]], Awaitable[None] | None]) -> None:
        self._listeners.append(fn)

    async def _reader(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if "id" in msg:
                    fut = self._pending.pop(int(msg["id"]), None)
                    if fut and not fut.done():
                        if "error" in msg:
                            err = msg.get("error") or {}
                            fut.set_exception(BrowserError(str(err.get("message") or err)))
                        else:
                            fut.set_result(msg.get("result", {}))
                    continue
                for fn in list(self._listeners):
                    try:
                        res = fn(msg)
                        if asyncio.iscoroutine(res):
                            asyncio.ensure_future(res)
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(BrowserError(f"browser link closed: {exc}"))
            self._pending.clear()

    async def send(self, method: str, params: dict[str, Any] | None = None, session_id: str | None = None, timeout: float = 40.0) -> dict[str, Any]:
        if self._closed:
            raise BrowserError("browser link closed")
        self._next_id += 1
        mid = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        message: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        try:
            await self._ws.send(json.dumps(message))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(mid, None)
            raise BrowserError(f"browser did not answer {method}") from exc


@dataclass
class CapturedResponse:
    url: str
    status: int
    body: str
    at: float = field(default_factory=time.time)

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except Exception:
            return None


class Page:
    """One attached page target."""

    def __init__(self, browser: "Browser", target_id: str, session_id: str) -> None:
        self.browser = browser
        self.target_id = target_id
        self.session_id = session_id
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.responses: list[CapturedResponse] = []
        self._pending_bodies: dict[str, tuple[str, int]] = {}
        self.dialogs: list[str] = []
        browser.cdp.on_event(self._on_event)

    def _on_event(self, msg: dict[str, Any]) -> None:
        if msg.get("sessionId") != self.session_id:
            return
        method = msg.get("method", "")
        params = msg.get("params", {}) or {}
        if method == "Network.responseReceived":
            resp = params.get("response", {}) or {}
            self._pending_bodies[str(params.get("requestId", ""))] = (str(resp.get("url", "")), int(resp.get("status", 0) or 0))
        elif method == "Network.loadingFinished":
            rid = str(params.get("requestId", ""))
            info = self._pending_bodies.pop(rid, None)
            if info:
                url, status = info
                if _interesting(url):
                    asyncio.ensure_future(self._fetch_body(rid, url, status))
        elif method == "Page.javascriptDialogOpening":
            self.dialogs.append(str(params.get("message", "")))
            asyncio.ensure_future(self._safe_send("Page.handleJavaScriptDialog", {"accept": True}))
        self.queue.put_nowait(msg)

    async def _fetch_body(self, request_id: str, url: str, status: int) -> None:
        try:
            res = await self.browser.cdp.send("Network.getResponseBody", {"requestId": request_id}, self.session_id, timeout=10)
            body = str(res.get("body", ""))
            if res.get("base64Encoded"):
                import base64

                body = base64.b64decode(body).decode("utf-8", "replace")
            self.responses.append(CapturedResponse(url=url, status=status, body=body))
        except Exception:
            pass

    async def _safe_send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        try:
            return await self.browser.cdp.send(method, params, self.session_id, timeout=timeout)
        except Exception:
            return {}

    async def init(self) -> None:
        await self.browser.cdp.send("Page.enable", session_id=self.session_id)
        await self.browser.cdp.send("Runtime.enable", session_id=self.session_id)
        await self.browser.cdp.send("Network.enable", session_id=self.session_id)
        try:
            await self.browser.cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": STEALTH_JS}, self.session_id)
        except Exception:
            pass

    async def navigate(self, url: str, timeout: float = 45.0) -> None:
        await self.browser.cdp.send("Page.navigate", {"url": url}, self.session_id, timeout=timeout)

    async def evaluate(self, expression: str, await_promise: bool = True, timeout: float = 30.0) -> Any:
        res = await self.browser.cdp.send(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": await_promise, "returnByValue": True, "userGesture": True},
            self.session_id,
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            detail = res["exceptionDetails"]
            text = detail.get("exception", {}).get("description") or detail.get("text") or "script failed"
            raise BrowserError(str(text))
        return (res.get("result") or {}).get("value")

    async def wait_for(self, js_condition: str, timeout: float = 30.0, interval: float = 1.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if await self.evaluate(f"Boolean({js_condition})", timeout=10):
                    return True
            except Exception:
                pass
            await asyncio.sleep(interval)
        return False

    async def wait_response(self, needle: str, timeout: float = 30.0, after: float = 0.0) -> CapturedResponse | None:
        """Wait for a captured network response whose URL contains ``needle``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for resp in list(self.responses):
                if needle in resp.url and resp.at >= after and resp.status < 500:
                    return resp
            await asyncio.sleep(0.5)
        return None

    async def close(self) -> None:
        try:
            await self.browser.cdp.send("Target.closeTarget", {"targetId": self.target_id}, timeout=10)
        except Exception:
            pass


def _interesting(url: str) -> bool:
    return any(part in url for part in ("/api/v4/", "/profile/api-tokens", "/api/v4/user", "/api/v4/accounts", "challenge", "turnstile"))


class Browser:
    """A launched Chromium process plus its browser-level CDP connection."""

    def __init__(self, user_data_dir: Path, proxy: str | None = None, executable: Path | None = None) -> None:
        self.user_data_dir = Path(user_data_dir)
        self.proxy = proxy
        self.executable = executable or find_browser()
        self.proc: asyncio.subprocess.Process | None = None
        self.cdp: CDP | None = None
        self._stderr_path = self.user_data_dir / "browser.err"
        self._tmp_profile: Path | None = None

    def _build_command(self) -> list[str]:
        if self.executable is None or not Path(self.executable).exists():
            raise BrowserError("no browser found")
        profile = self.user_data_dir
        if any(ch in str(profile) for ch in ' "') or len(str(profile)) > 70:
            # Chromium dislikes long/non-ASCII user-data paths on Windows.
            tmp_root = Path(os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp")
            self._tmp_profile = tmp_root / f"grt-prof-{os.urandom(4).hex()}"
            profile = self._tmp_profile
        profile.mkdir(parents=True, exist_ok=True)
        cmd = [str(self.executable), *LAUNCH_FLAGS]
        headless = _headless_enabled()
        if headless:
            cmd += ["--headless=new", "--mute-audio", "--hide-scrollbars"]
        pos = os.environ.get("GRETONG_BROWSER_WINDOW_POS", "80,80").strip() or "80,80"
        size = os.environ.get("GRETONG_BROWSER_WINDOW_SIZE", "1280,1000").strip() or "1280,1000"
        if headless:
            cmd += [f"--window-size={size}", "--remote-debugging-port=0", f"--user-data-dir={profile}"]
        else:
            cmd += [f"--window-position={pos}", f"--window-size={size}", "--remote-debugging-port=0", f"--user-data-dir={profile}"]
        proxy = _normalize_proxy(self.proxy)
        if proxy:
            cmd.append(f"--proxy-server={proxy}")
        ua_flag = os.environ.get("GRETONG_UA_VANILLA", "").strip().lower()
        # Headless Chrome advertises "HeadlessChrome" unless overridden, which
        # bot checks reject immediately; always send a regular Chrome UA there.
        if headless or (ua_flag and ua_flag not in ("0", "false", "no", "off")):
            cmd.append(f"--user-agent={vanilla_ua(_browser_version(self.executable))}")
        return cmd

    async def __aenter__(self) -> "Browser":
        await self.launch()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def launch(self, timeout: float = 40.0) -> None:
        cmd = self._build_command()
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        # A reused slot profile still has the previous run's DevToolsActivePort;
        # remove it so we never connect to a stale, already-closed port.
        stale_port = self._profile_port_file()
        if stale_port is not None:
            try:
                stale_port.unlink()
            except OSError:
                pass
        err_fh = open(self._stderr_path, "ab")
        creationflags = 0
        if sys.platform.startswith("win"):
            creationflags = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0)
        try:
            self.proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=err_fh, creationflags=creationflags)
        finally:
            err_fh.close()
        try:
            port_file = self._profile_port_file()
            deadline = time.monotonic() + timeout
            port = ""
            while time.monotonic() < deadline:
                if self.proc.returncode is not None:
                    raise BrowserError("browser refused the session")
                if port_file and port_file.exists():
                    try:
                        port = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
                    except Exception:
                        port = ""
                    if port:
                        break
                await asyncio.sleep(0.25)
            if not port:
                raise BrowserError("browser refused the session")
            self.cdp = CDP(f"ws://127.0.0.1:{port}{await self._browser_ws_path(port)}")
            await self.cdp.connect()
        except Exception:
            await self.close()
            raise

    def _profile_port_file(self) -> Path | None:
        # The command uses self._tmp_profile only after _build_command ran.
        profile = self._tmp_profile or self.user_data_dir
        return profile / "DevToolsActivePort"

    async def _browser_ws_path(self, port: str) -> str:
        import aiohttp

        for _ in range(20):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
                    async with session.get(f"http://127.0.0.1:{port}/json/version") as resp:
                        data = await resp.json(content_type=None)
                    ws = str(data.get("webSocketDebuggerUrl") or "")
                    if ws:
                        from urllib.parse import urlsplit

                        return urlsplit(ws).path or "/devtools/browser"
            except Exception:
                await asyncio.sleep(0.25)
        return "/devtools/browser"

    async def new_page(self, url: str = "about:blank") -> Page:
        if not self.cdp:
            raise BrowserError("browser is not running")
        target = await self.cdp.send("Target.createTarget", {"url": url})
        target_id = str(target.get("targetId") or "")
        attached = await self.cdp.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = str(attached.get("sessionId") or "")
        page = Page(self, target_id, session_id)
        await page.init()
        return page

    async def clear_cookies(self) -> None:
        if not self.cdp:
            return
        try:
            await self.cdp.send("Network.clearBrowserCookies")
        except Exception:
            pass
        for origin in ("https://dash.cloudflare.com", "https://www.cloudflare.com", "https://cloudflare.com"):
            try:
                await self.cdp.send(
                    "Storage.clearDataForOrigin",
                    {"origin": origin, "storageTypes": "cookies,local_storage,indexeddb,service_workers,cache_storage"},
                )
            except Exception:
                pass

    def _kill_tree(self) -> None:
        """Kill the browser process and all Chromium child processes."""
        proc = self.proc
        if proc is None:
            return
        if sys.platform.startswith("win"):
            pid = getattr(proc, "pid", None)
            if pid:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception:
                    pass
        elif proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                pass

    async def close(self) -> None:
        if self.cdp is not None:
            try:
                await self.cdp.send("Browser.close", timeout=5)
            except Exception:
                pass
            await self.cdp.close()
            self.cdp = None
        proc = self.proc
        if proc is not None:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except Exception:
                    pass
            if proc.returncode is None:
                self._kill_tree()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=8)
                except Exception:
                    try:
                        proc.kill()
                        await asyncio.wait_for(proc.wait(), timeout=3)
                    except Exception:
                        pass
            self.proc = None
        if self._tmp_profile is not None:
            shutil.rmtree(self._tmp_profile, ignore_errors=True)
            self._tmp_profile = None


# ------------------------------------------------------------------ DOM steps
async def _trusted_mouse_click(page: Page, x: float, y: float) -> None:
    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
        await page.browser.cdp.send(
            "Input.dispatchMouseEvent",
            {"type": kind, "x": float(x), "y": float(y), "button": "left", "clickCount": 1},
            page.session_id,
            timeout=10,
        )
        await asyncio.sleep(0.06)


async def element_rect(page: Page, selector: str) -> dict[str, float] | None:
    """Scroll ``selector`` into view and return its viewport rectangle."""
    script = r"""
    ((selector) => {
      const el = document.querySelector(selector);
      if (!el) return null;
      el.scrollIntoView({block: 'center', inline: 'center'});
      const r = el.getBoundingClientRect();
      return JSON.stringify({x: r.left, y: r.top, w: r.width, h: r.height});
    })(%s)
    """ % json.dumps(selector)
    try:
        raw = await page.evaluate(script)
    except BrowserError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return {k: float(data.get(k) or 0) for k in ("x", "y", "w", "h")}


async def trusted_click(page: Page, selector: str, timeout: float = 10.0) -> bool:
    """Click the first element matching ``selector`` with trusted CDP input."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rect = await element_rect(page, selector)
        if rect and rect["w"] > 0 and rect["h"] > 0:
            await asyncio.sleep(0.15)
            # Re-read the rectangle after scrolling has settled.
            rect = await element_rect(page, selector) or rect
            try:
                await _trusted_mouse_click(page, rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2)
                return True
            except Exception:
                pass
        await asyncio.sleep(0.3)
    return False


async def fill_signup_form(page: Page, email: str, password: str) -> bool:
    """Fill e-mail + password fields on the sign-up page, if present."""
    script = r"""
    ((email, password) => {
      const set = (el, value) => {
        const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        setter.call(el, value);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      };
      const emailEl = document.querySelector('[data-testid=signup-input-email]')
        || document.querySelector('input[name=signup_email]')
        || document.querySelector('input[type=email]')
        || document.querySelector('#email');
      if (!emailEl) return 'no-email';
      set(emailEl, email);
      const pwEl = document.querySelector('[data-testid=signup-input-password]')
        || document.querySelector('input[name=password]')
        || document.querySelector('input[type=password]');
      if (pwEl) set(pwEl, password);
      const terms = document.querySelector('[data-testid*=terms] input[type=checkbox]')
        || document.querySelector('input[type=checkbox]')
        || document.querySelector('[role=checkbox]');
      if (terms) {
        if (terms.tagName === 'INPUT') {
          if (!terms.checked) terms.click();
        } else if (terms.getAttribute('aria-checked') !== 'true') {
          terms.click();
        }
      }
      return 'ok';
    })(%s, %s)
    """ % (json.dumps(email), json.dumps(password))
    try:
        return (await page.evaluate(script)) == "ok"
    except BrowserError:
        return False


async def solve_turnstile(page: Page, attempts: int = 4, timeout: float = 10.0) -> bool:
    """Click the Turnstile widget with trusted mouse input until it solves.

    Cloudflare's sign-up page renders the challenge inside
    ``[data-testid=challenge-widget-container]`` and writes the response into a
    hidden ``input[name=cf_challenge_response]``.  Synthetic JS clicks do not
    count as user activation, so we dispatch real CDP mouse events and retry
    until the hidden token is populated.
    """
    token_js = r"""
    (() => {
      const el = document.querySelector('input[name=cf_challenge_response], textarea[name=cf_challenge_response]');
      return el ? String(el.value || '').length : 0;
    })()
    """
    try:
        if int(await page.evaluate(token_js) or 0) > 0:
            return True
    except Exception:
        pass
    container_selectors = (
        "[data-testid=challenge-widget-container]",
        "iframe[src*='challenges.cloudflare.com']",
    )
    for _attempt in range(max(1, attempts)):
        clicked = False
        for selector in container_selectors:
            rect = await element_rect(page, selector)
            if not rect or rect["w"] <= 0 or rect["h"] <= 0:
                continue
            await asyncio.sleep(0.2)
            rect = await element_rect(page, selector) or rect
            x = rect["x"] + min(28.0, max(8.0, rect["w"] / 2))
            y = rect["y"] + min(60.0, max(8.0, rect["h"] / 2))
            try:
                await _trusted_mouse_click(page, x, y)
                clicked = True
            except Exception:
                clicked = False
            break
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if int(await page.evaluate(token_js) or 0) > 0:
                    return True
            except Exception:
                pass
            if clicked:
                await asyncio.sleep(0.5)
            else:
                break
        await asyncio.sleep(0.5)
    try:
        return int(await page.evaluate(token_js) or 0) > 0
    except Exception:
        return False


async def click_submit(page: Page, selector: str | None = None, timeout: float = 12.0) -> bool:
    """Submit the visible form with a trusted click (JS click as fallback)."""
    selectors = [selector] if selector else ["button[type=submit]", "button[data-testid*=signup]", "form button"]
    for candidate in selectors:
        if not candidate:
            continue
        # Wait briefly until the button exists and is enabled.
        await page.wait_for(
            "(() => { const b = document.querySelector(%s); return Boolean(b) && !b.disabled; })()" % json.dumps(candidate),
            timeout=min(8.0, timeout),
            interval=0.25,
        )
        if await trusted_click(page, candidate, timeout=min(3.0, timeout)):
            return True
    script = r"""
    (() => {
      const btn = document.querySelector('button[type=submit]') || document.querySelector('button[data-testid*=signup]') || document.querySelector('form button');
      if (!btn) return false;
      btn.click();
      return true;
    })()
    """
    try:
        return bool(await page.evaluate(script))
    except BrowserError:
        return False


async def fill_login_form(page: Page, email: str, password: str, timeout: float = 30.0) -> bool:
    """Fill the Cloudflare login form using trusted clicks + text insertion."""
    if not await page.wait_for(
        "document.querySelector('[data-testid=login-input-email], input[type=email], input[name=email]')",
        timeout=timeout,
        interval=0.5,
    ):
        return False
    for selector, text in (
        ("[data-testid=login-input-email], input[type=email], input[name=email]", email),
        ("[data-testid=login-input-password], input[type=password]", password),
    ):
        rect = await element_rect(page, selector)
        if not rect:
            return False
        await asyncio.sleep(0.2)
        rect = await element_rect(page, selector) or rect
        try:
            await _trusted_mouse_click(page, rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2)
            await asyncio.sleep(0.15)
            try:
                await page.evaluate(
                    "(() => { const el = document.querySelector(%s); if (el) { el.focus(); if (el.select) el.select(); } })()" % json.dumps(selector)
                )
            except Exception:
                pass
            await page.browser.cdp.send("Input.insertText", {"text": text}, page.session_id, timeout=10)
            await asyncio.sleep(0.3)
        except Exception:
            return False
    return True


async def login(page: Page, email: str, password: str, timeout: float = 45.0) -> bool:
    """Log into the Cloudflare dashboard (trusted typing + Turnstile wait)."""
    if not await fill_login_form(page, email, password, timeout=min(30.0, timeout)):
        return False
    submit = "button[type=submit]"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            enabled = await page.evaluate("(() => { const b = document.querySelector('button[type=submit]'); return Boolean(b) && !b.disabled; })()")
            token_len = int(
                await page.evaluate("(() => { const i = document.querySelector('input[name=cf_challenge_response]'); return i ? i.value.length : 0; })()") or 0
            )
            widget = bool(await page.evaluate("Boolean(document.querySelector('[data-testid=challenge-widget-container]'))"))
        except Exception:
            enabled, token_len, widget = False, 0, False
        if enabled and (token_len > 0 or not widget):
            break
        await asyncio.sleep(0.5)
    if not await click_submit(page, submit, timeout=8.0):
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            href = str(await page.evaluate("location.href") or "")
        except Exception:
            href = ""
        if "/login" not in href and ("/home" in href or "two-factor-interstitial" in href or href.rstrip("/") in ("https://dash.cloudflare.com",)):
            return True
        await asyncio.sleep(1.0)
    try:
        href = str(await page.evaluate("location.href") or "")
    except Exception:
        href = ""
    return "/login" not in href


async def fill_verification_code(page: Page, code: str) -> bool:
    script = r"""
    ((code) => {
      const set = (el, value) => {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        setter.call(el, value);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      };
      const el = document.querySelector('input[name=signup_verification_code]')
        || document.querySelector('input[autocomplete="one-time-code"]')
        || document.querySelector('input[name*=verif]') || document.querySelector('input[name*=code]');
      if (!el) return false;
      set(el, code);
      const form = el.closest('form');
      const btn = form ? form.querySelector('button[type=submit], button') : null;
      if (btn) btn.click();
      return true;
    })(%s)
    """ % json.dumps(code)
    try:
        return bool(await page.evaluate(script))
    except BrowserError:
        return False


async def read_hook_responses(page: Page, needle: str = "") -> list[dict[str, Any]]:
    """Return the JS fetch/XHR hook recordings from the current page."""
    try:
        raw = await page.evaluate("JSON.stringify((window.__grt && window.__grt.responses) || [])")
        items = json.loads(raw or "[]")
    except Exception:
        items = []
    out: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and (not needle or needle in str(item.get("url", ""))):
            body = item.get("body")
            parsed = None
            if isinstance(body, str):
                try:
                    parsed = json.loads(body)
                except Exception:
                    parsed = None
            out.append({**item, "json": parsed})
    return out
