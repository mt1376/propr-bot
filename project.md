# Propr Trading Bot — Project Overview

## Core idea

Automated trading on propr.xyz (Hyperliquid prop-challenge accounts).
A Telegram bot + CLI that opens positions with **risk-based sizing**, **SL/TP
brackets**, and **client-side price-trigger entries**, designed to run 24/7 as
a local daemon.

## What it does

- Commands via Telegram (multi-line input, slash optional) or CLI: `open`,
  `trigger`, `close`, `cancel`, `/status`, `/triggers`, `untrigger`, `/wizard`
- Risk sizing: `qty = (equity × risk%) ÷ (entry − SL)`, rounded down to the
  asset's minimum step (BTC 0.001, ETH 0.01, SOL 0.1, …)
- Atomic bracket group per position: entry (market/limit) + `stop_market` SL +
  `take_profit_market` TP, optional TP2 ladder (position splits 50/50, SL keeps
  full size); a rejected batch leaves nothing
- Trigger entries: propr has no native trigger order → the bot polls the
  Hyperliquid mid every 2 s and fires the whole bracket when the level is
  crossed (`below`/`above`); triggers persist in `triggers.json`
- Margin auto-enforce: before every open, sets margin-config to **isolated +
  highest accepted leverage** (overrides → 4x → 2x → 1x); rejects SLs too wide
  for the leverage (liquidation-before-SL guard)
- Notification engine: 2 s poll of orders; SL/TP fill → alert with realized
  P&L to every allowed user; first poll = baseline (no spam of old fills)
- Access control is fail-closed: `ALLOWED_USERS` unset or empty ⇒ everyone is
  denied; the same list receives notifications
- Self-healing daemon: `bot.pid` single-instance guard, internal polling
  restart loop, optional Windows autostart + watchdog scripts

## Architecture

Single-file philosophy; the core is stdlib-only (urllib — no requests, no
python-dotenv; `.env` is parsed by hand).

| File | Role |
|---|---|
| `propr_entry.py` | Core engine, importable: `api()` (urllib, custom UA), `open_position()`, `watch_and_open()`, `ensure_margin()`, `fetch_mid()` (allMids → l2Book `xyz:` fallback), `canonical_asset()`, `sym_of()`, `get_max_leverage()`; CLI entry point |
| `propr_bot.py` | Telegram bot (aiogram 3): multi-line command parsers, handlers (all sync work in `asyncio.to_thread`), `/wizard` FSM with inline buttons, engine loop (2 s), `triggers.json` persistence, `bot.pid` guard, `--engine-only` headless mode |
| `.env` | Secrets only: `PROPR_API_KEY`, `TELEGRAM_BOT_TOKEN`, `ALLOWED_USERS` (see `.env.example`) |
| `scripts/ProprTraderBot.bat` + `scripts/ProprTraderBot.watchdog.vbs` | Optional Windows boot autostart (hidden pythonw, PID single-instance guard, log file) and a watchdog launcher for Task Scheduler |
| `triggers.json` | Armed trigger entries (runtime state, gitignored) |

## API gotchas (learned live — the docs are incomplete here)

1. **The API WAF blocks the default urllib user agent** (403 error 1010) →
   always send `User-Agent: propr-sdk/0.1.0`. (curl works by default; urllib
   does not.)
2. **Group orders: SL/TP `side` must ALIGN with `positionSide`** (error 13096)
   — a long position uses `side: buy` on its exits too. Standalone
   attachments keyed by `positionId` use the opposite side (the docs example
   is correct only for that case).
3. **HIP-3/pre-IPO assets need the `xyz:` prefix** in orders (404 error 13450
   with the plain name) and in margin-config PUT bodies (error 13304 even at
   leverage 1). GET accepts the plain name. `canonical_asset()` auto-prefixes
   by checking whether the symbol appears in `allMids`.
4. **Atomic groups**: a rejected batch leaves nothing (no partial fills).
5. **Trigger orders rest as `pending`, not `open`** — filtering with
   `?status=open` misses them.
6. **`reduceOnly: true` on every exit** — selling without it opens a reverse
   position.
7. **No native trigger entry** (error 13056) — client-side polling is the
   design.
8. **`GET /margin-config/{asset}` is a catch-all** — it returns 200 for any
   string, so it is NOT an availability check (validate HIP-3 symbols via the
   Hyperliquid l2Book `xyz:` probe instead).
9. **Equity** = `balance + totalUnrealizedPnl + isolatedPositionMargin`.
10. Cancel returns 201 (accept 200 too); `intentId` is a ULID used for
    idempotency; `orderGroupId` is required for groups with more than one
    order; HIP-3 margin-config PUTs need the `xyz:` asset form.
11. Rate limits: propr 1200/min; the bot uses ~30/min — never an issue in
    practice (burst-tested 60 requests with 0×429).

## Trading conventions

- Default risk 1% of equity; live orders should always carry explicit
  parameters.
- Partial-close 35% at ~2R makes a position risk-free (X = 100/(RR+1); 35%
  covers fees) — available as `close ASSET 35`.
- Liquidation guard: SL distance must be below ~0.9/leverage or the order is
  rejected.
- Multi-line Telegram input: `open ETH` / `long` / `sl 1900` / `tp 1960` /
  `tp2 2200` / `risk 1`; triggers use the `entry <price>` keyword with
  `above`/`below` after the side.
- Don't run two consumers against the same Telegram bot token at the same
  time (Telegram is single-consumer; concurrent polling causes update
  conflicts and double-firing risk).
- One API key per account; if a key is leaked, revoke it in propr settings
  and update `.env`.

## Operations

- **Daemon**: run `propr_bot.py` with `pythonw` (hidden window, independent
  of any terminal) — `scripts/ProprTraderBot.bat` handles this: PID
  single-instance guard, log to `bot_autostart.log`.
- **Self-healing**: an optional Task Scheduler entry can run
  `ProprTraderBot.watchdog.vbs` every 5 minutes → the launcher checks
  `bot.pid` and restarts the bot if the process is dead. The polling loop has
  an internal restart-on-error behavior for transient network issues.
- **Manual restart**: kill the `propr_bot.py` process, then run the watchdog
  script (or wait for the scheduled run).
- **Testing**: after any bot change, compile-check both files
  (`python -m py_compile propr_entry.py propr_bot.py`) and confirm
  `python -c "import propr_bot"` loads with no secrets configured.
- Memory footprint ~165 MB; the 2 s engine poll means SL/TP alerts and
  trigger fires land within ~2–5 s.

## Roadmap / ideas

- Done: risk sizing, TP2 ladder, trigger entries, margin auto-enforce,
  multi-line input, autostart, HIP-3 support, fail-closed access control.
- Ideas: auto-move SL to break-even after TP1 fills; challenge-rule guards
  (daily loss / drawdown from challenge-attempts); portfolio `/status` with
  daily P&L; multi-account support.
