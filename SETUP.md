# ChromeAlertReader — Setup & Run

This is the investigation phase of the alert reader. The script opens Warrior
Trading in a Playwright-controlled Chrome window, waits for you to log in, then
navigates to your Momo scanner alerts popout and logs everything the dashboard
sends or receives, so we can figure out exactly how alerts are delivered.

## What you need

- Python 3.10 or newer, with `pip` on your PATH.
  - Check by opening PowerShell and running: `python --version`
- Google Chrome installed (you already have this).
- Your Warrior Trading login.

## One-time setup

Open PowerShell or Command Prompt and run, from this folder:

    cd C:\Users\tapes\TradingStuff\AlertDetection\ChromeAlertReader
    pip install playwright
    python -m playwright install chromium

(The `playwright install chromium` step downloads a backup browser in case
Playwright can't drive your installed Chrome. It's a one-time ~150 MB download.)

## Configure (if needed)

Open `alert_reader.py` and check the two URLs near the top:

- `LOGIN_URL` — the Warrior Trading member login page. Should be fine as-is.
- `POPOUT_URL` — your Momo scanner alerts popout. Already filled in with the
  URL you gave me. **This URL contains your userId and a session hash. Keep
  this file in your private workspace folder and don't share it.** If alerts
  stop loading later, open the popout in your normal Chrome and copy a fresh
  URL into this variable.

There's also `LOGIN_WAIT_SEC = 60`, which is how long the script pauses on the
login page so you can log in by hand. Bump it up if a minute isn't enough.

## Run it

    python alert_reader.py

What happens:

1. A new Chrome window opens, controlled by Playwright, on the Warrior Trading
   login page.
2. The first time, log in inside that window. You have ~60 seconds before the
   script navigates onward — log in quickly, then just leave the window alone.
3. Your login is saved to a `profile/` folder next to the script and reused on
   future runs — you won't need to log in again.
4. After the wait, the script navigates to your Momo alerts popout.
5. It then starts printing every network event the dashboard generates:
   - `WS OPEN / WS RECV / WS SEND` — WebSocket connections and frames
   - `HTTP 200 GET …` — REST API calls whose URLs look alert-related
   - `DOM rows …` — a snapshot of the visible alerts list, every 30 seconds
6. Everything also gets written to `traffic.log` next to the script.

Stop with **Ctrl+C** in the terminal.

## What to share back

After it has been running for a few minutes (today's fine even with markets
closed — the initial connection, login redirects, and any WebSocket handshakes
are what we need), share the `traffic.log` file with me. From that I can tell:

- whether alerts come over WebSocket, SSE, or polling
- what an alert's data shape looks like
- which endpoint is the right one to tap

…and from there we'll trim this investigation script down into the real-time
reader that just listens for alerts and prints all the details.

## Troubleshooting

**`python: command not found`** — install Python from https://www.python.org/downloads/
and tick "Add Python to PATH" during install.

**`pip: command not found`** — usually fixed by reinstalling Python with the
PATH option, or running `python -m pip install playwright` instead of `pip`.

**Chrome opens but the popout page is blank / says "log in"** — the 60s wait
wasn't enough, or the login didn't take. Stop the script (Ctrl+C), re-run, and
log in faster. Or bump `LOGIN_WAIT_SEC` higher in `alert_reader.py`.

**"Chrome is already running" / profile lock error** — close any Chrome that
might be using `./profile`, then re-run. Your normal Chrome uses a different
profile dir, so it shouldn't conflict.

**Nothing alert-related shows up in the log** — could be that the popout
loaded but is empty (e.g., markets closed and no recent rows). The
`traffic.log` from page-load alone is still useful — share it anyway.

**Warrior shows a captcha or device verification** — complete it manually in
the Playwright Chrome window. Once you're in, the session is saved.
