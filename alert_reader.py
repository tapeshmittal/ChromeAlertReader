"""
Warrior Trading - Real-time Alert Reader (Investigation phase)

What this script does
---------------------
Opens the Warrior Trading member site inside a Playwright-driven Chrome window,
waits for you to log in, then navigates to your Momo scanner alerts popout and
logs EVERY network event the dashboard generates:

  * Every WebSocket that opens, and every frame received/sent on it
  * Every XHR/fetch response whose URL or content type looks like alert data
  * A periodic snapshot of the on-screen alerts table (as a fallback)

Output goes to the terminal AND to traffic.log next to this script, so you can
share the log file afterwards.

The goal of THIS script is investigation: figure out how alerts are delivered.
Once we know that, we'll trim it down into the real-time reader.

One-time setup (Windows PowerShell or cmd)
------------------------------------------
    pip install playwright
    python -m playwright install chromium

(Playwright will use your installed Chrome via channel="chrome" - the
chromium install above is just a safety net.)

Run it
------
    python alert_reader.py

The first time you run it, a Chrome window opens on the Warrior Trading login
page. Log in inside that window. Your login is saved to ./profile and reused
next time.

Stop with Ctrl+C.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import (
    sync_playwright,
    Page,
    WebSocket,
    Response,
    BrowserContext,
)

# Local credentials - never committed. Copy config_local.example.py to
# config_local.py and fill in your values before running.
try:
    from config_local import WARRIOR_HASH, WARRIOR_USER_ID, WARRIOR_SOURCE_CODE
except ImportError:
    print(
        "ERROR: config_local.py not found.\n"
        "  Copy config_local.example.py to config_local.py and fill in\n"
        "  your Warrior Trading hash + userId from your chatroom URL."
    )
    sys.exit(1)

# ============================================================
# CONFIG - edit these
# ============================================================

# The Warrior Trading member login page.
LOGIN_URL = "https://www.warriortrading.com/login-member/"

# Seconds to wait on the login page before navigating to the popout.
# Long enough to log in by hand the first time. On subsequent runs your
# session is already saved in ./profile, so this just passes by.
LOGIN_WAIT_SEC = 60

# The Momo scanner alerts popout. Built from config_local.py - your hash,
# userId, and sourceCode are never committed. If alerts stop loading,
# open the popout in your normal Chrome and update config_local.py.
POPOUT_URL = (
    f"https://chatroom.warriortrading.com/dashboard"
    f"?hash={WARRIOR_HASH}&page=Alert&userId={WARRIOR_USER_ID}"
    f"&sourceCode={WARRIOR_SOURCE_CODE}&roomId=scanner-Momo&mainId=0B82&popout=false"
)

# Folder where Chrome stores the logged-in session. Keep it next to this script.
PROFILE_DIR = Path(__file__).parent / "profile"

# Where the captured traffic is written.
LOG_FILE = Path(__file__).parent / "traffic.log"

# How often (seconds) to log a snapshot of the alerts table rows.
DOM_DUMP_INTERVAL_SEC = 30

# Substrings in a response URL that suggest it might carry alert data.
# We only log responses whose URL matches one of these, to keep the log readable.
LIKELY_API_KEYWORDS = (
    "alert", "scan", "scanner", "momo", "tick", "stream", "feed",
    "signal", "api", "ws", "socket", "push", "event", "dashboard",
    "chatroom", "warriortrading",
)

# Cap on how much of each payload to log (so a huge frame doesn't flood the log).
MAX_PAYLOAD_CHARS = 1500

# Candidate selectors for the alert rows. The dashboard isn't a plain <table>,
# so we try a few patterns and use the first one that matches.
ALERT_ROW_SELECTORS = (
    "table tbody tr",
    "[role='row']",
    "[class*='row']",
    "[class*='Alert']",
    "[class*='alert']",
)

# ============================================================


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


_log_fh = LOG_FILE.open("a", buffering=1, encoding="utf-8")


def log(line: str) -> None:
    msg = f"[{_now()}] {line}"
    print(msg, flush=True)
    _log_fh.write(msg + "\n")


def _truncate(s: str) -> str:
    if len(s) <= MAX_PAYLOAD_CHARS:
        return s
    return s[:MAX_PAYLOAD_CHARS] + f"... <truncated, total {len(s)} chars>"


# -------- WebSocket handling --------


def _attach_ws_listeners(ws: WebSocket) -> None:
    log(f"WS OPEN   {ws.url}")

    def on_recv(payload):
        text = payload if isinstance(payload, str) else f"<{len(payload)} bytes binary>"
        log(f"WS RECV   {ws.url}\n           {_truncate(str(text))}")

    def on_sent(payload):
        text = payload if isinstance(payload, str) else f"<{len(payload)} bytes binary>"
        log(f"WS SEND   {ws.url}\n           {_truncate(str(text))}")

    def on_close():
        log(f"WS CLOSE  {ws.url}")

    ws.on("framereceived", on_recv)
    ws.on("framesent", on_sent)
    ws.on("close", on_close)


# -------- HTTP response handling --------


def _on_response(resp: Response) -> None:
    url = resp.url
    low = url.lower()
    if not any(k in low for k in LIKELY_API_KEYWORDS):
        return

    ctype = (resp.headers or {}).get("content-type", "")
    if "html" in ctype or "css" in ctype or "javascript" in ctype or "image" in ctype:
        return

    body = ""
    try:
        body = resp.text()
    except Exception as e:
        body = f"<could not read body: {e}>"

    log(
        f"HTTP {resp.status} {resp.request.method} {url}\n"
        f"           content-type={ctype}\n"
        f"           body={_truncate(body)}"
    )


# -------- Periodic DOM snapshot (fallback) --------


def _dump_table(page: Page) -> None:
    for selector in ALERT_ROW_SELECTORS:
        try:
            rows = page.eval_on_selector_all(
                selector,
                "rs => rs.slice(0, 5).map(r => r.innerText.replace(/\\s+/g, ' ').trim())",
            )
        except Exception:
            continue
        if rows:
            log(f"DOM rows via {selector!r} (showing up to 5 of {len(rows)}):")
            for i, r in enumerate(rows):
                log(f"           [{i}] {r}")
            return
    log("DOM dump: no matching rows found for any candidate selector.")


# -------- Wiring + main loop --------


def _wire_page(page: Page) -> None:
    page.on("websocket", _attach_ws_listeners)
    page.on("response", _on_response)


def main() -> int:
    log("=" * 70)
    log("Starting alert reader")
    log(f"  Login URL:    {LOGIN_URL}")
    log(f"  Popout URL:   {POPOUT_URL}")
    log(f"  Profile dir:  {PROFILE_DIR}")
    log(f"  Log file:     {LOG_FILE}")
    log("=" * 70)

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        try:
            ctx: BrowserContext = p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                channel="chrome",
                args=["--start-maximized"],
                viewport=None,
            )
        except Exception as e:
            log(f"Could not launch installed Chrome (channel=chrome): {e}")
            log("Falling back to Playwright's bundled Chromium.")
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                args=["--start-maximized"],
                viewport=None,
            )

        ctx.on("page", _wire_page)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        _wire_page(page)

        log(f"Navigating to login page: {LOGIN_URL}")
        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            log(f"Login navigation reported: {e} (continuing anyway)")

        log(
            f"If this is the first run, log in to Warrior Trading inside the "
            f"Chrome window now. Waiting {LOGIN_WAIT_SEC}s before opening the "
            f"alerts popout."
        )
        page.wait_for_timeout(LOGIN_WAIT_SEC * 1000)

        log(f"Navigating to alerts popout: {POPOUT_URL}")
        try:
            page.goto(POPOUT_URL, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            log(f"Popout navigation reported: {e} (continuing anyway)")

        log(
            f"Snapshotting the alerts table every "
            f"{DOM_DUMP_INTERVAL_SEC}s. Ctrl+C to stop."
        )

        try:
            while True:
                page.wait_for_timeout(DOM_DUMP_INTERVAL_SEC * 1000)
                _dump_table(page)
        except KeyboardInterrupt:
            log("Ctrl+C received - shutting down.")
        finally:
            try:
                ctx.close()
            except Exception:
                pass
            _log_fh.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
