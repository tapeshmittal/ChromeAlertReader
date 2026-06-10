# ChromeAlertReader

Captures Warrior Trading's Momo (Small Cap High of the Day) scanner alerts in
real time, by driving a Chrome browser with Playwright and watching the
dashboard's DOM for new alert rows.

Alerts are persisted to `alerts_YYYY-MM-DD.jsonl` (one JSON object per line)
and printed to the terminal as they arrive. Median capture latency is ~2
seconds from when an alert appears in the panel to when it lands on disk.

## How it works

1. **Login + dashboard nav.** Script launches Chrome via Playwright with a
   persistent profile, opens the Warrior login page, waits for you to sign in
   (or uses your saved session), then navigates to the chatroom dashboard.
2. **DOM observation.** A MutationObserver is injected into every page; it
   finds every `<table>` whose headers match the alert-row shape (Time,
   Symbol, Price, Volume, etc.) and watches the table body for new rows.
3. **Panel labelling.** Each captured row is tagged with the panel it came
   from (`"Small Cap - High of Day Momentum (Online)"`,
   `"Top Gainers: HH:MM - HH:MM (Online)"`, etc.) by hunting for the
   `(Online)` / `(Offline)` status marker in nearby DOM text.
4. **Persistence.** Rows are deduped by cell content and appended to
   `alerts_YYYY-MM-DD.jsonl` line-buffered, so each new alert hits disk
   immediately on receipt.

## Setup

```powershell
# Install Python deps
pip install playwright
python -m playwright install chromium

# Set up your session credentials
copy config_local.example.py config_local.py
# Edit config_local.py and fill in WARRIOR_HASH + WARRIOR_USER_ID
# (find them in your chatroom URL: ...?hash=XXXX&userId=YYYY&...)

# Run
python alert_reader_prod.py
```

The Chrome window opens on the Warrior login page. On a fresh profile, log in
manually during the `LOGIN_WAIT_SEC` window — your session is then saved to
`./profile/` for all future runs. Once the chatroom renders with your saved
layout, the DOM observer kicks in automatically and captures begin.

## Files

| Path                          | Purpose |
|---|---|
| `alert_reader_prod.py`        | Main script — runs all day, captures and persists alerts |
| `alert_reader.py`             | Original investigation script with verbose HTTP / WebSocket logging |
| `SETUP.md`                    | Step-by-step setup notes for first-time install |
| `config_local.example.py`     | Template — copy to `config_local.py` and fill in your values |
| `config_local.py` (gitignored)| Your actual hash + userId |
| `profile/` (gitignored)       | Chrome's saved login session |
| `alerts_YYYY-MM-DD.jsonl` (gitignored) | Captured alerts |
| `diagnostic_*.log` (gitignored)| Per-run diagnostic output |

## Configuration knobs

Most knobs live near the top of `alert_reader_prod.py`:

- `LOGIN_WAIT_SEC` — how long to wait on the login page (20 once your profile
  is warm; 60 for the first run when you have to log in manually).
- `WIDGET` — which scanner widget to listen for (`"Momo"`).
- `HISTORICAL_PREVIEW_COUNT` — how many today-so-far alerts to preview on
  startup.

## Notes on the captured data

Each alert row in the JSONL has the shape:

```json
{
  "source": "dom",
  "panel": "Small Cap - High of Day Momentum (Online)",
  "cells": ["07:58:14 am", "PTLE", "6.50", "219.85K", "6.22M",
            "42.17", "13,338.10", "-19.21", "16.70", "7.65K",
            "Former Momo Stock"],
  "captured_at": "2026-06-09 07:58:15"
}
```

11 columns: Time / Symbol / Price / Volume / Float / RelVol Daily /
RelVol 5min % / Gap % / Change From Close % / Short Interest / Strategy Name.

Filter to just Small Cap HOD alerts by strategy:

```powershell
Select-String -Path .\alerts_2026-06-09.jsonl `
  -Pattern '"Squeeze|Low Float|Former Momo'
```

## Security

- **`config_local.py` and `profile/` are gitignored.** Never commit them.
- The `hash` and `userId` values in `config_local.py` are session-bound and
  could be used to impersonate your Warrior Trading account if leaked.
- Captured alerts are personal trading data; the `alerts_*.jsonl` files are
  gitignored.
