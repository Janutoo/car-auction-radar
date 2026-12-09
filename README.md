# Car Auction Radar 🚗📡

[![Tests](https://github.com/Janutoo/car-auction-radar/actions/workflows/tests.yml/badge.svg)](https://github.com/Janutoo/car-auction-radar/actions/workflows/tests.yml)

A Telegram bot that watches North American car auctions and posts new cars that match your filters
to a Telegram group, one forum topic per search. I built it to find cars worth importing to Poland,
and it runs 24/7 on a VPS, serving a Telegram community group.

> The bot's messages, commands and detailed docs are in Polish.

## What it does

- **Watches three sources:** bid.cars (Copart + IAAI USA), Copart (USA and Canada) and IAAI Canada.
- **Filters cars precisely:** make, model, year, mileage (miles converted to km), engine power, trim
  keywords, damage type, title documents that block export, sellers and auction date.
- **Posts readable offers:** photos, mileage, engine, damage, title, price and a coarse "auction in X h"
  countdown. Offers are edited only when something visible changes and refreshed before Telegram's 48 h limit.
- **Decodes VINs** with the NHTSA API (engine code, power, drive, plant) and adds trim equipment notes.
- **Tracks ships** carrying the cars (`/ship`, live AIS data from aisstream.io): position on a map,
  destination port, ETA and daily reports.
- **Runs a community group:** read-only car topics, an open chat topic, pinned rules, join-request approval
  and inline buttons (❤️ send me this offer privately, 🙈 hide, 🔗 open).
- **Admin tools in private chat:** `/status`, `/filtry`, `/ustaw`, `/wylacz`, `/sprawdz`, `/alerty`,
  plus a watchdog that alerts admins and backs up the database.
- **Daily exchange rates** (USD, CAD, EUR, CHF) from the Polish central bank (NBP).

## How it works

```
config.yaml ──► watcher.py ──► sources (Playwright + JSON APIs) ──► filters ──► SQLite (seen cars)
                    │                                                              │
                    └──────────── Telegram Bot API (topics, buttons, edits) ◄──────┘
ships.py ──► aisstream.io WebSocket ──► SQLite (ship positions) ──► /ship replies and daily reports
```

- **Python 3.11+**, **Playwright** with real Chrome, **SQLite**, Telegram Bot API over plain HTTP,
  WebSockets for AIS data.
- Network errors on one source do not stop the others. Transient failures are retried, and admins are
  alerted only when a problem persists.
- The bot never solves CAPTCHAs itself. When a site asks for human
  verification, an admin completes it by hand over VNC.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

cp .env.example .env               # Telegram bot token and group id
cp config.example.yaml config.yaml # your searches

.venv/bin/python watcher.py --test-telegram   # check the bot can post
.venv/bin/python watcher.py --once --dry-run  # one pass, print instead of sending
.venv/bin/python watcher.py                   # run in a loop
```

Offline run on a saved API response:

```bash
.venv/bin/python watcher.py --fixture tests/fixtures/volvo_search.json --dry-run --once
```

Tests:

```bash
python -m unittest discover -s tests
```

## Deployment

- **VPS with systemd** (recommended): Chrome on a virtual display with VNC over an SSH tunnel.
  See [docs/DEPLOY.pl.md](docs/DEPLOY.pl.md) and `deploy/install-vps.sh`.
- **Docker:** `docker compose up -d --build`.
- **Linux desktop:** `deploy/install-linux-desktop.sh`.

Full configuration guide (Polish): [docs/USAGE.pl.md](docs/USAGE.pl.md).

## Disclaimer

This is a personal, non-commercial project. It only reads public search results, does not bid and does
not bypass bot protection. Copart, IAAI and bid.cars have their own terms of use:
check them and respect them before running the bot. Not affiliated with any of these services.

## License

[PolyForm Noncommercial 1.0.0](LICENSE): free for personal, educational and other noncommercial use.
For commercial use, contact the author ([@Janutoo](https://github.com/Janutoo)).
