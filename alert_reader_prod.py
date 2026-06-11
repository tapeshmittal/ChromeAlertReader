"""
Warrior Trading - Momo Scanner Alert Reader (Production)

What it does
------------
* Opens the Momo scanner popout inside a Playwright-driven Chrome window
  (uses the same persistent profile as the investigation script - if you
  already logged in there, you won't have to log in again).
* Watches every HTTP response from
      https://scan-prod.warriortrading.com/alert?widget=Momo
  which the dashboard polls automatically every ~30-180 seconds.
* On the FIRST response of the run, prints a summary of today's historical
  alerts (count, breakdown by strategy, the most recent 10) instead of
  dumping thousands of lines.
* From then on, prints every NEW alert with all its details as it arrives.
* Appends every alert (historical + live) to alerts_YYYY-MM-DD.jsonl next
  to this script - one JSON object per line, ready for analysis.
* Re-running the script mid-day re-uses the JSONL: alerts already saved
  are loaded into the seen-set so they aren't reprinted or duplicated.

Run
---
    python alert_reader_prod.py

Stop with Ctrl+C.
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Iterable


from playwright.sync_api import (
    sync_playwright,
    Page,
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
# CONFIG
# ============================================================

LOGIN_URL = "https://www.warriortrading.com/login-member/"
# 60s for the one-time profile-warmup manual flow. Drop back to 20 once
# Warrior's localStorage has been populated by a successful manual login.
LOGIN_WAIT_SEC = 60

# Every Chrome window the script should open to mirror your normal setup.
# To populate this: in your normal Chrome, look at each Warrior Trading
# window you have open, copy the URL straight from its address bar, and
# paste it as one entry below. No editing needed.
#
# Two flavours of URL you'll see:
#  * Your MAIN dashboard window has a bare URL (no page= / roomId= /
#    mainId=). Warrior loads your saved layout and renders every panel
#    you've arranged inside that one window. Put this URL FIRST - it
#    becomes the primary window and gets maximized.
#  * Each POPPED-OUT window has a URL with page=, roomId=, mainId=, etc.
#    Each one opens as its own Chrome window.
#
# All windows share the same login session.
#
# SENSITIVE: these URLs contain your userId and a session hash. Keep this
# file private. If alerts stop loading, copy fresh URLs from your normal
# Chrome and paste them here.
POPOUT_URLS = [
    # The bare main dashboard URL. Loads your saved layout with multiple
    # panels embedded (including the Momo Alert one), so this is where
    # /alert?widget=Momo polling fires from.
    #
    # Warrior Trading is now configured server-side to auto-open your
    # secondary popout windows on login - so the script only needs to
    # navigate to the main dashboard. Those popouts come up on their own
    # and our response handler attaches to them via ctx.on("page", ...).
    #
    # If you ever want the script to force-open additional windows
    # itself (instead of relying on the server-side auto-open), just add
    # more URLs to this list - the multi-window loop in main() handles them.
    f"https://chatroom.warriortrading.com/dashboard"
    f"?hash={WARRIOR_HASH}&userId={WARRIOR_USER_ID}&sourceCode={WARRIOR_SOURCE_CODE}",
]

# Which scanner widget to watch. "Momo" = Small Cap High of the Day.
WIDGET = "Momo"

# How many of today's most-recent historical alerts to print in the startup
# summary. Everything is saved to JSONL regardless.
HISTORICAL_PREVIEW_COUNT = 10

# Local watcher server (running in WSL) that tracks tickers to watch.
# A POST is fired here for every real-time DOM alert except "Running Up
# Alerts". Dedup happens server-side, so it's safe to fire repeatedly for
# the same ticker.
WATCHER_ADD_URL = "http://localhost:8787/add/{ticker}"
WATCHER_SKIP_PANELS = {"Running Up Alerts"}
WATCHER_REQUEST_TIMEOUT_SEC = 1

PROFILE_DIR = Path(__file__).parent / "profile"

TODAY = datetime.now().strftime("%Y-%m-%d")
ALERTS_JSONL = Path(__file__).parent / f"alerts_{TODAY}.jsonl"

# Diagnostic file - everything that gets _log()'d is also written here for
# later analysis. A new file is created per script run, timestamped so the
# newest run sorts last in directory listings. Safe to delete any time.
# If a run's log grows past DIAGNOSTIC_LOG_MAX_BYTES, it rolls over to a new
# file timestamped at the time of rollover.
_RUN_STARTED_AT = datetime.now().strftime("%Y-%m-%d_%H%M%S")
DIAGNOSTIC_LOG_MAX_BYTES = 1 * 1024 * 1024  # 1 MB


def _diagnostic_log_path() -> Path:
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    return Path(__file__).parent / f"diagnostic_{ts}.log"


DIAGNOSTIC_LOG = _diagnostic_log_path()

# ============================================================

# A response URL is considered an alerts payload if it contains this substring.
ALERT_URL_NEEDLE = f"/alert?widget={WIDGET}"

# Module-level state.
_seen: set[tuple] = set()
_first_batch_done = False
_jsonl_fh = None  # opened in main()


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# Diagnostic logger - line-buffered append to DIAGNOSTIC_LOG and console.
_diag_fh = DIAGNOSTIC_LOG.open("a", buffering=1, encoding="utf-8")


def _log(msg: str) -> None:
    global _diag_fh
    line = f"[{_now_str()}] {msg}"
    print(line, flush=True)
    try:
        if _diag_fh.tell() >= DIAGNOSTIC_LOG_MAX_BYTES:
            _diag_fh.close()
            _diag_fh = _diagnostic_log_path().open("a", buffering=1, encoding="utf-8")
        _diag_fh.write(line + "\n")
    except Exception:
        pass


def _alert_key(a: dict) -> tuple:
    """Stable, unique key for a single alert."""
    return (a.get("ts"), a.get("symbol"), a.get("strategy"), a.get("event"))


def _fields(a: dict) -> dict:
    return {f.get("id"): f.get("val") for f in a.get("fields", []) if isinstance(f, dict)}


def _short_symbol(symbol: str) -> str:
    # API returns "US-MTVA" - strip the exchange prefix for display.
    if isinstance(symbol, str) and "-" in symbol:
        return symbol.split("-", 1)[1]
    return symbol or "?"


def _fmt_alert(a: dict, prefix: str) -> str:
    f = _fields(a)
    ticker = _short_symbol(a.get("symbol", ""))
    news = a.get("news") or {}
    news_line = ""
    if isinstance(news, dict) and news.get("headline"):
        url = news.get("storyurl", "")
        news_line = f"\n  News:        {news['headline']}\n               {url}"

    return (
        f"[{_now_str()}] {prefix}\n"
        f"  Time:        {f.get('Time', '-')}\n"
        f"  Ticker:      {ticker}\n"
        f"  Price:       ${f.get('Close Price', '-')}\n"
        f"  Strategy:    {f.get('Strategy', a.get('strategy', '-'))}\n"
        f"  Event:       {a.get('event', '-')}\n"
        f"  Volume:      {f.get('Volume Today', '-')}\n"
        f"  Float:       {f.get('Float', '-')}\n"
        f"  Rel Vol 5m:  {f.get('Rel Vol - 5 Min', '-')}\n"
        f"  Rel Gap:     {f.get('Rel Gap', '-')}\n"
        f"  Rel Gain:    {f.get('Rel Gain/Loss', '-')}\n"
        f"  Short Int:   {f.get('Short Interest', '-')}"
        f"{news_line}"
    )


def _fmt_alert_short(a: dict) -> str:
    f = _fields(a)
    return (
        f"  {f.get('Time', '-'):>14}  "
        f"{_short_symbol(a.get('symbol', '')):<6} "
        f"${str(f.get('Close Price', '-')):>8}  "
        f"{f.get('Strategy', a.get('strategy', '-'))}"
    )


def _load_existing_seen() -> int:
    """Populate _seen from a previously-written JSONL for today."""
    if not ALERTS_JSONL.exists():
        return 0
    count = 0
    try:
        with ALERTS_JSONL.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    a = json.loads(line)
                except json.JSONDecodeError:
                    continue
                _seen.add(_alert_key(a))
                count += 1
    except OSError as e:
        print(f"[warn] could not pre-load {ALERTS_JSONL}: {e}")
    return count


def _persist(alerts: Iterable[dict]) -> None:
    assert _jsonl_fh is not None
    for a in alerts:
        _jsonl_fh.write(json.dumps(a, separators=(",", ":")) + "\n")


def _sort_chronological(alerts: list[dict]) -> list[dict]:
    return sorted(alerts, key=lambda a: a.get("ts") or 0)


def _print_first_batch_summary(new_alerts: list[dict]) -> None:
    print()
    print("=" * 70)
    print(f"Loaded {len(new_alerts)} historical alert(s) from today's batch")
    print(f"(Total saved to {ALERTS_JSONL.name}: {len(_seen)})")
    print("=" * 70)

    if new_alerts:
        strat_counts = Counter(
            (_fields(a).get("Strategy") or a.get("strategy") or "?")
            for a in new_alerts
        )
        print("\nBy strategy:")
        for s, c in strat_counts.most_common():
            print(f"  {c:>5}  {s}")

        print(f"\nMost recent {HISTORICAL_PREVIEW_COUNT}:")
        recent = _sort_chronological(new_alerts)[-HISTORICAL_PREVIEW_COUNT:]
        for a in recent:
            print(_fmt_alert_short(a))

    print()
    print("=" * 70)
    print("Listening for new alerts. Ctrl+C to stop.")
    print("=" * 70)
    print()


def _process_batch(alerts: list[dict]) -> None:
    global _first_batch_done

    new_alerts = []
    for a in alerts:
        k = _alert_key(a)
        if k in _seen:
            continue
        _seen.add(k)
        new_alerts.append(a)

    if new_alerts:
        _persist(new_alerts)

    if not _first_batch_done:
        _first_batch_done = True
        _print_first_batch_summary(new_alerts)
        return

    for a in _sort_chronological(new_alerts):
        print(_fmt_alert(a, "NEW ALERT"))
        print()


def _on_response(resp: Response) -> None:
    url = resp.url

    # DIAGNOSTIC: log every HTTP response that could conceivably carry alert
    # data, from *any* domain. We confirmed alerts aren't coming through
    # warriortrading.com directly, so a third-party push provider is the
    # next suspect (Pusher, PubNub, Ably, Firebase, etc.).
    ctype = (resp.headers or {}).get("content-type", "")
    looks_like_data = (
        "json" in ctype
        or "event-stream" in ctype
        or "text/plain" in ctype
        or "octet-stream" in ctype
    )
    # Always log Warrior responses (so we don't lose existing signal), plus
    # any other data-looking response from a non-noise host.
    HTTP_NOISE_HOSTS = (
        "google-analytics.com", "googletagmanager.com", "doubleclick.net",
        "facebook.com", "facebook.net", "bing.com", "yahoo.com",
        "t.co", "twitter.com", "hotjar.com", "nr-data.net",
        "mktoresp.com", "privy.com", "privymktg.com",
        "googleads.g.doubleclick.net", "google.com/pagead",
    )
    host_is_noise = any(h in url.lower() for h in HTTP_NOISE_HOSTS)

    should_log = ("warriortrading.com" in url) or (looks_like_data and not host_is_noise)

    if should_log:
        sse_flag = "  <<< SSE STREAM" if "event-stream" in ctype else ""
        try:
            body_len = len(resp.body() or b"")
        except Exception:
            body_len = -1
        _log(f"HTTP {resp.status} {resp.request.method} {url[:140]} "
             f"ctype={ctype} body_bytes={body_len}{sse_flag}")

    if ALERT_URL_NEEDLE not in url:
        return
    try:
        data = resp.json()
    except Exception as e:
        _log(f"could not parse /alert response: {e}")
        return

    if not isinstance(data, dict):
        return
    alerts = data.get("data")
    if not isinstance(alerts, list) or not alerts:
        return

    _process_batch(alerts)


# Skip WebSocket URLs that match any of these substrings - known noise sources
# (video streams, analytics, etc.) - so the console stays focused on Warrior
# alert traffic only.
_WS_URL_NOISE_DENYLIST = (
    "hotjar",        # analytics
    "nanocosmos",    # Warrior's livestream video
    "h5live",        # Warrior's livestream video
    "google-analytics",
    "googletagmanager",
)


def _ws_url_is_noise(url: str) -> bool:
    low = url.lower()
    return any(needle in low for needle in _WS_URL_NOISE_DENYLIST)


def _on_ws_open(ws) -> None:
    # Always log every WS OPEN, even noise ones, so we have full visibility
    # into which channels Warrior is using. We just skip frame logging for
    # known-noise sources.
    is_noise = _ws_url_is_noise(ws.url)
    suffix = "  (noise - frames suppressed)" if is_noise else ""
    _log(f"WS OPEN: {ws.url}{suffix}")

    if is_noise:
        ws.on("close", lambda: _log(f"WS CLOSE: {ws.url}  (was filtered)"))
        return

    def _on_frame_recv(payload):
        if isinstance(payload, bytes):
            return
        text = str(payload)
        if len(text) <= 3:
            return
        _log(f"WS<- {ws.url[:80]}: {text[:600]}")

    def _on_frame_sent(payload):
        if isinstance(payload, bytes):
            return
        text = str(payload)
        if len(text) <= 3:
            return
        _log(f"WS-> {ws.url[:80]}: {text[:300]}")

    def _on_ws_close():
        _log(f"WS CLOSE: {ws.url}")

    ws.on("framereceived", _on_frame_recv)
    ws.on("framesent", _on_frame_sent)
    ws.on("close", _on_ws_close)


def _wire(page: Page) -> None:
    page.on("response", _on_response)
    page.on("websocket", _on_ws_open)
    page.on("console", _on_console)


# Captured console.log lines starting with this prefix come from our injected
# WebSocket interceptor. They report WebSocket activity that Playwright's
# native `page.on("websocket", ...)` doesn't see - especially WebSockets opened
# inside Web Workers.
_INJECTED_PREFIX = "[WSINJECT]"
_DOMALERT_PREFIX = "[DOMALERT]"


def _on_console(msg) -> None:
    text = msg.text
    if text.startswith(_INJECTED_PREFIX):
        # Filter out the relentless Nanocosmos video-keyframe noise - we've
        # confirmed that channel doesn't carry alerts.
        if "nanocosmos" in text.lower():
            return
        if "onRandomAccessPoint" in text:
            return
        _log(text)
    elif text.startswith(_DOMALERT_PREFIX):
        # DOM-observed alert row. Log it and persist a minimal record.
        _log(text)
        _persist_dom_alert(text)


def _notify_watcher(ticker: str) -> None:
    """Fire-and-forget POST to the local WSL watcher server to add a ticker."""
    url = WATCHER_ADD_URL.format(ticker=ticker)

    def _send():
        try:
            req = urllib.request.Request(url, method="POST")
            urllib.request.urlopen(req, timeout=WATCHER_REQUEST_TIMEOUT_SEC).close()
            _log(f"[WATCHER] POST {url} -> ok")
        except Exception as e:
            _log(f"[WATCHER] POST {url} -> failed: {e}")

    threading.Thread(target=_send, daemon=True).start()


def _persist_dom_alert(text: str) -> None:
    """Persist a DOM-observed alert row to alerts_YYYY-MM-DD.jsonl.

    The payload after the prefix is either a JSON object `{panel: str, cells: [...], initial: bool}`
    (when a row was captured) or a JSON-decodable string for status lines like
    `observer attached panel=...`. We persist actual rows only.

    For real-time rows (initial=False), notify the local watcher server with
    the ticker - unless the alert is from the "Running Up Alerts" panel.
    """
    payload = text[len(_DOMALERT_PREFIX):].strip()
    if not payload.startswith("{"):
        return
    try:
        parsed = json.loads(payload)
    except Exception:
        return
    if not isinstance(parsed, dict):
        return
    cells = parsed.get("cells")
    if not isinstance(cells, list) or not cells:
        return
    record = {
        "source": "dom",
        "panel": parsed.get("panel", ""),
        "cells": cells,
        "captured_at": _now_str(),
    }
    try:
        if _jsonl_fh is not None:
            _jsonl_fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except Exception:
        pass

    if not parsed.get("initial", False):
        strategy = cells[-1] if len(cells) >= 2 else ""
        ticker = cells[1] if len(cells) >= 2 else ""
        if ticker and strategy not in WATCHER_SKIP_PANELS:
            _notify_watcher(ticker)


# JavaScript injected into every page/document before any other script runs.
# It monkey-patches `WebSocket` so we capture opens, sends, and frames from
# any context within the page - including Web Workers (which spawn their own
# WebSockets that Playwright's page-level event doesn't catch).
# Watches every alert-shaped table on the dashboard for newly inserted rows.
# We don't lock to a specific panel title because Warrior's actual DOM titles
# might differ from the visible panel labels - it's safer to capture all
# tables that look like scanner outputs and tag each captured row with which
# panel it came from. Filtering by panel/ticker/strategy can happen later.
_DOM_ALERT_INJECTION_JS = r"""
(() => {
    if (window.__alertDomObserverInstalled) return;
    window.__alertDomObserverInstalled = true;
    const PREFIX = "[DOMALERT]";
    const SEEN = new Set();

    function isAlertLikeTable(table) {
        // Header heuristic: includes "time" plus at least one of
        // "symbol"/"price", plus "volume" or "vol".
        const headers = table.querySelectorAll("thead th, thead td");
        const text = Array.from(headers)
            .map(h => (h.innerText || "").toLowerCase())
            .join("|");
        return text.includes("time") &&
               (text.includes("symbol") || text.includes("price")) &&
               (text.includes("volume") || text.includes("vol"));
    }

    function findPanelTitle(table) {
        // Warrior's panel titles ALL contain "(Online)" or "(Offline" as a
        // status marker. Walk up at most 6 levels (we shouldn't need more
        // to escape the panel body) and at each level check IMMEDIATE
        // children only - if we find a short child whose text contains
        // the marker, that's our header. Limiting to immediate-children
        // prevents bleed-through into a sibling panel's subtree.
        const STATUS_RE = /\((Online|Offline)/;
        let cur = table;
        for (let i = 0; i < 6 && cur && cur.parentElement; i++) {
            cur = cur.parentElement;
            for (const child of cur.children) {
                if (child === table || child.contains(table)) continue;
                const text = (child.innerText || "").trim();
                if (!text || text.length > 300) continue;
                if (STATUS_RE.test(text)) {
                    return text;
                }
            }
        }
        return "";
    }

    function processRow(table, panelTitle, node, initial) {
        if (!node || node.nodeType !== 1) return;
        if (node.tagName !== "TR") return;
        try {
            const cells = Array.from(node.querySelectorAll("td"))
                .map(c => (c.innerText || "").replace(/\s+/g, " ").trim());
            if (!cells.length) return;
            // Dedup by cells only - panel title can change when Warrior
            // rolls 5-minute time windows over (e.g. "08:20-08:25" becomes
            // "08:25-08:30"), and including the title in the key would
            // cause every alert to be re-emitted as "new" on rollover.
            const fp = cells.join("|");
            if (SEEN.has(fp)) return;
            SEEN.add(fp);
            const payload = { panel: panelTitle, cells: cells, initial: !!initial };
            console.log(PREFIX + " " + JSON.stringify(payload));
        } catch (e) {}
    }

    function scanTableRows(table, initial) {
        // Walk every currently-rendered row and emit any we haven't seen.
        // Re-resolve the panel title each pass so 5-minute-window rollovers
        // (e.g. "Top Gainers: 08:20-08:25" -> "08:25-08:30") get picked up.
        const panelTitle = findPanelTitle(table);
        table.__alertPanelTitle = panelTitle;
        const tbody = table.querySelector("tbody") || table;
        const rows = tbody.querySelectorAll("tr");
        for (const node of rows) processRow(table, panelTitle, node, initial);
    }

    function attachToTable(table) {
        if (table.__alertObserved) {
            // Already attached. Just refresh the cached title so subsequent
            // captures use the current panel header text.
            table.__alertPanelTitle = findPanelTitle(table);
            return;
        }
        table.__alertObserved = true;
        table.__alertPanelTitle = findPanelTitle(table);
        const tbody = table.querySelector("tbody") || table;
        // Fast path: MutationObserver fires synchronously on insertions.
        const obs = new MutationObserver((mutations) => {
            // Resolve title at fire-time, not at attach-time, so rollovers
            // produce correctly-labeled records.
            const panelTitle = findPanelTitle(table);
            table.__alertPanelTitle = panelTitle;
            for (const m of mutations) {
                for (const node of m.addedNodes) processRow(table, panelTitle, node, false);
            }
        });
        obs.observe(tbody, { childList: true, subtree: true });
        console.log(PREFIX + " observer attached  panel=" + JSON.stringify(table.__alertPanelTitle));
        // Immediately scan existing rows so we don't miss anything that was
        // already in the table before we attached. These are historical/
        // backfill rows, not real-time alerts.
        scanTableRows(table, true);
    }

    function debugDumpTables() {
        if (window.__alertDebugDumped) return;
        const tables = document.querySelectorAll("table");
        if (tables.length === 0) return;  // nothing yet, try again later
        window.__alertDebugDumped = true;
        console.log(PREFIX + " DEBUG found " + tables.length + " <table> element(s) on page");
        for (let i = 0; i < tables.length; i++) {
            const t = tables[i];
            const theadCells = Array.from(t.querySelectorAll("thead th, thead td"))
                .map(h => (h.innerText || "").replace(/\s+/g, " ").trim());
            const firstRowCells = Array.from(t.querySelectorAll("tr:first-child > *"))
                .map(c => (c.innerText || "").replace(/\s+/g, " ").trim());
            const tbodyRowCount = t.querySelectorAll("tbody tr").length;
            const matched = isAlertLikeTable(t);
            const cls = (t.className || "").toString().slice(0, 120);
            console.log(PREFIX + " DEBUG table[" + i + "] matched=" + matched +
                " bodyRows=" + tbodyRowCount +
                " class=" + JSON.stringify(cls) +
                " thead=" + JSON.stringify(theadCells.slice(0, 12)) +
                " firstRow=" + JSON.stringify(firstRowCells.slice(0, 12)));
        }
    }

    function scan() {
        debugDumpTables();
        for (const t of document.querySelectorAll("table")) {
            if (isAlertLikeTable(t)) attachToTable(t);
        }
    }

    function fullScanAllTables() {
        for (const t of document.querySelectorAll("table")) {
            if (t.__alertObserved) scanTableRows(t, false);
        }
    }

    // Install the doc-level mutation observer once the DOM exists.
    // add_init_script runs at document-start, BEFORE document.body or
    // document.documentElement are guaranteed to exist - so we wait.
    function installDocObserver() {
        const target = document.body || document.documentElement;
        if (!target) {
            setTimeout(installDocObserver, 50);
            return;
        }
        const docObserver = new MutationObserver(() => scan());
        docObserver.observe(target, { childList: true, subtree: true });
        // Also do an initial scan now that the DOM is at least partially ready.
        scan();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", installDocObserver);
    } else {
        installDocObserver();
    }
    // Periodic re-attach in case the SPA replaces a table wholesale.
    setInterval(() => {
        if (document.body || document.documentElement) scan();
    }, 5000);
    // Periodic full-row scan: the SAFETY NET. Catches anything the
    // MutationObserver misses (in-place updates, batched re-renders,
    // burst-summary mutations of existing rows). 250ms cadence trades
    // 4x more CPU on the scan (still negligible - few tables, few rows
    // each) for ~750ms shorter tail latency on missed alerts.
    setInterval(() => {
        if (document.body || document.documentElement) fullScanAllTables();
    }, 250);
})();
"""


_WEBSOCKET_INJECTION_JS = r"""
(() => {
    if (window.__wsInterceptInstalled) return;
    window.__wsInterceptInstalled = true;
    const PREFIX = "[WSINJECT]";
    const trim = (s, n) => {
        if (typeof s !== "string") return "";
        return s.length <= n ? s : s.slice(0, n) + "...";
    };
    const NATIVE_WS = window.WebSocket;
    function WrappedWS(url, protocols) {
        const ws = protocols === undefined
            ? new NATIVE_WS(url)
            : new NATIVE_WS(url, protocols);
        console.log(PREFIX + " WS OPEN " + url);
        const origSend = ws.send.bind(ws);
        ws.send = function(data) {
            try {
                if (typeof data === "string") {
                    console.log(PREFIX + " WS-> " + url + " :: " + trim(data, 300));
                }
            } catch (e) {}
            return origSend(data);
        };
        ws.addEventListener("message", (e) => {
            try {
                if (typeof e.data === "string") {
                    console.log(PREFIX + " WS<- " + url + " :: " + trim(e.data, 600));
                } else if (e.data instanceof ArrayBuffer) {
                    // skip binary
                } else if (e.data instanceof Blob) {
                    // skip binary
                }
            } catch (err) {}
        });
        ws.addEventListener("close", () => {
            console.log(PREFIX + " WS CLOSE " + url);
        });
        return ws;
    }
    WrappedWS.prototype = NATIVE_WS.prototype;
    WrappedWS.CONNECTING = NATIVE_WS.CONNECTING;
    WrappedWS.OPEN = NATIVE_WS.OPEN;
    WrappedWS.CLOSING = NATIVE_WS.CLOSING;
    WrappedWS.CLOSED = NATIVE_WS.CLOSED;
    window.WebSocket = WrappedWS;
})();
"""


def _maximize_all_chrome_top_level_windows() -> int:
    """Find every visible top-level Chrome browser window and try really hard
    to put it into Windows' true maximized state.

    Strategy: poll for up to 8 seconds waiting for at least one Chrome window
    to appear, then for each one we found, throw three different Win32 calls
    at it (ShowWindow + ShowWindowAsync + PostMessage WM_SYSCOMMAND) since
    Chrome has been observed to ignore any one of them in isolation.

    Filters by window *class* ("Chrome_WidgetWin_1") so it catches the login
    page, dashboard, popouts - any Chrome browser window. Doesn't care about
    title text.

    Windows only. No-op on macOS / Linux.

    Caveat: if you also have your normal Chrome open at the same moment, its
    windows have the same class and will also be maximized.
    """
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        import time
        from ctypes import wintypes
    except Exception:
        return 0

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    SW_MAXIMIZE = 3
    WM_SYSCOMMAND = 0x0112
    SC_MAXIMIZE = 0xF030

    EnumWindowsProc = ctypes.WINFUNCTYPE(
        ctypes.c_bool, wintypes.HWND, wintypes.LPARAM
    )

    def _find_chrome_windows() -> list:
        found: list = []

        def _cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, buf, 256)
            if buf.value == "Chrome_WidgetWin_1":
                found.append(hwnd)
            return True

        user32.EnumWindows(EnumWindowsProc(_cb), 0)
        return found

    # Poll up to 8s for the Chrome window to appear.
    deadline = time.monotonic() + 8.0
    hwnds: list = []
    while time.monotonic() < deadline:
        hwnds = _find_chrome_windows()
        if hwnds:
            break
        time.sleep(0.2)

    if not hwnds:
        return 0

    # Hammer the maximize: three different APIs, twice each with a small delay.
    for _ in range(2):
        for hwnd in hwnds:
            try:
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
            try:
                user32.ShowWindowAsync(hwnd, SW_MAXIMIZE)
            except Exception:
                pass
            user32.PostMessageW(hwnd, WM_SYSCOMMAND, SC_MAXIMIZE, 0)
        time.sleep(0.3)

    return len(hwnds)


def main() -> int:
    global _jsonl_fh

    print(f"=== Warrior Trading Momo alert reader ===")
    print(f"  Profile dir: {PROFILE_DIR}")
    print(f"  Alerts file: {ALERTS_JSONL}")
    print(f"  Widget:      {WIDGET}")

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    preloaded = _load_existing_seen()
    if preloaded:
        print(f"  Pre-loaded {preloaded} alerts already saved for today.")
        # Don't re-summarize those as "first batch"; treat them as known.
        # (We still want a summary of the live batch, so we leave
        # _first_batch_done = False; the summary will only show *new* alerts.)

    _jsonl_fh = ALERTS_JSONL.open("a", buffering=1, encoding="utf-8")

    chrome_args = [
        "--start-maximized",
        # Belt-and-suspenders: if --start-maximized is ignored, ask Chrome
        # to come up at a very large size positioned at (0,0). Chrome clips
        # to screen, so visually this looks maximized even if the OS still
        # considers the window in "normal" state.
        "--window-position=0,0",
        "--window-size=4000,3000",
        # Allow window.open() to spawn the extra popout windows without
        # being intercepted by the popup blocker.
        "--disable-popup-blocking",
    ]

    with sync_playwright() as p:
        # no_viewport=True is the parameter that makes the page viewport
        # equal to the actual Chrome window's content area. Without it,
        # Playwright pins each page to a fixed 1280x720 viewport even when
        # the window itself is much larger - which leaves any page wider
        # than 1280px with empty space on the right.
        try:
            ctx: BrowserContext = p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                channel="chrome",
                chromium_sandbox=True,  # avoid the "--no-sandbox" warning bar
                args=chrome_args,
                no_viewport=True,
            )
        except Exception as e:
            print(f"  channel=chrome failed ({e}); falling back to bundled chromium")
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                chromium_sandbox=True,
                args=chrome_args,
                no_viewport=True,
            )

        # WS interceptor RE-ENABLED. Yesterday's working logs had 20+
        # WSINJECT lines, so this wasn't the cause of the blank page.
        # The real cause is missing localStorage state from a fresh profile.
        try:
            ctx.add_init_script(_WEBSOCKET_INJECTION_JS)
            print("  WebSocket interceptor installed via add_init_script.")
        except Exception as e:
            print(f"  WebSocket interceptor install failed: {e}")

        # DOM observer RE-ENABLED. Yesterday's working logs had 120+
        # DOMALERT lines, so this wasn't the cause of the blank page.
        try:
            ctx.add_init_script(_DOM_ALERT_INJECTION_JS)
            print("  DOM alert observer installed via add_init_script.")
        except Exception as e:
            print(f"  DOM alert observer install failed: {e}")

        ctx.on("page", _wire)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        _wire(page)

        # Maximize the just-opened Chrome window NOW, before any navigation.
        # The login page (and everything after) will render into a maximized
        # window, and Chrome saves "maximized" to ./profile for future runs.
        try:
            n = _maximize_all_chrome_top_level_windows()
            print(f"  Win32 maximize (pre-nav): {n} Chrome window(s) targeted.")
        except Exception as e:
            print(f"  Win32 maximize failed: {e}")

        print(f"\nNavigating to {LOGIN_URL}")
        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            print(f"  (login nav) {e}")

        # Second maximize attempt - after the login page renders, in case
        # Chrome reset window state during navigation.
        try:
            n = _maximize_all_chrome_top_level_windows()
            print(f"  Win32 maximize (post-login-nav): {n} Chrome window(s) targeted.")
        except Exception:
            pass

        print(f"Waiting {LOGIN_WAIT_SEC}s. Log in inside the Chrome window if needed.")
        page.wait_for_timeout(LOGIN_WAIT_SEC * 1000)

        if not POPOUT_URLS:
            print("  ERROR: POPOUT_URLS is empty. Add at least one URL.")
            return 1

        primary_url, *extra_urls = POPOUT_URLS

        # If you've already navigated into the chatroom yourself during the
        # login wait (recommended: log in via the warriortrading.com flow,
        # then click through to the chatroom so Warrior generates a fresh
        # session-bound URL), don't override with our hardcoded URL.
        current_url = page.url or ""
        if "chatroom.warriortrading.com" in current_url:
            print(f"Already in chatroom ({current_url[:80]}...). "
                  f"Skipping auto-nav to hardcoded URL.")
        else:
            print(f"Navigating primary window (1 of {len(POPOUT_URLS)}): {primary_url}")
            try:
                page.goto(primary_url, wait_until="domcontentloaded", timeout=60_000)
            except Exception as e:
                print(f"  (primary nav) {e}")

        # Open each additional URL as its own separate Chrome window.
        for i, extra_url in enumerate(extra_urls, start=2):
            print(f"Opening popout window {i} of {len(POPOUT_URLS)}.")
            opened = False
            # Preferred: window.open() with "popup" feature -> new window.
            try:
                page.evaluate(
                    "url => { window.open(url, '_blank', "
                    "'popup,width=1100,height=750'); }",
                    extra_url,
                )
                opened = True
            except Exception as e:
                print(f"  (window.open failed: {e}; falling back to new tab)")

            # Fallback: open as a new tab in the same context.
            if not opened:
                try:
                    new_page = ctx.new_page()
                    new_page.goto(extra_url, wait_until="domcontentloaded",
                                  timeout=60_000)
                except Exception as e:
                    print(f"  (fallback tab open failed: {e})")

            # Give Chrome a beat to register the new window before opening
            # the next one.
            page.wait_for_timeout(1000)

        print(
            "\nReady. Arrange / maximize any of the windows manually as needed.\n"
            "Response handler is attached to every window in the context,\n"
            "so alerts are captured no matter which window polls them.\n"
        )

        try:
            while True:
                # The dashboard polls /alert on its own; we just need to keep
                # the page alive and our response handler attached.
                page.wait_for_timeout(60_000)
        except KeyboardInterrupt:
            print("\nCtrl+C received - shutting down.")
        finally:
            try:
                ctx.close()
            except Exception:
                pass
            if _jsonl_fh is not None:
                _jsonl_fh.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
