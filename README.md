# propr-bot

A Telegram bot + CLI for trading [propr.xyz](https://propr.xyz) prop-challenge
accounts (Hyperliquid perps) with **risk-based sizing**, **SL/TP brackets**,
and **client-side price-trigger entries** — designed to run 24/7 on a local
machine.

Everything runs against propr's REST API (`https://api.propr.xyz/v1`) and
Hyperliquid's public price feed. The core (`propr_entry.py`) is stdlib-only.

## Demo

[![propr-bot promo](assets/propr-promo-poster.png)](assets/propr-promo.mp4)

Click the poster to play the 15-second monochrome showreel: risk-first sizing,
atomic SL/TP brackets, 2-second price triggers, 24/7 self-healing daemon —
rendered with [Remotion](https://www.remotion.dev).

> ⚠️ **Trading with real money is risky.** This software is provided as-is
> for educational purposes. You are solely responsible for your trades.
> See the [Risk disclaimer](#risk-disclaimer).

---

## Features

- **Risk-based sizing** — `qty = (equity × risk%) ÷ (entry − SL)`, rounded down
  to each asset's minimum step (BTC 0.001, ETH 0.01, SOL 0.1, …).
- **Atomic bracket groups** — one request per position: entry (market or
  limit) + `stop_market` SL + `take_profit_market` TP, with an optional TP2
  ladder (position splits 50/50 across the two TPs; SL always covers the full
  size). A rejected batch places nothing.
- **Client-side trigger entries** — propr's API has no native trigger entry,
  so the bot polls the Hyperliquid mid price and fires the whole bracket the
  moment the level is crossed (`below` / `above`). Trigger entries persist in
  `triggers.json` and survive restarts.
- **Margin auto-enforce** — before every open it sets the account's
  margin-config to **isolated + the highest leverage the server accepts**
  (overrides → 4x → 2x → 1x), and rejects SLs that are too wide for the
  leverage (liquidation-before-SL guard).
- **Telegram interface (aiogram 3)** — multi-line commands, a guided
  `/wizard` with buttons, `/status`, partial closes, trigger management.
  Access is controlled by `ALLOWED_USERS` (fail-closed: unset ⇒ everyone is
  denied).
- **Notification engine** — polls open orders every 2 s; when an SL/TP fills
  it sends an alert with realized P&L to every allowed user. The first poll
  seeds a baseline so old fills are never re-reported.
- **Self-healing daemon** — `bot.pid` single-instance guard, polling restart
  loop (network blips), and optional Windows autostart + watchdog scripts.

## Architecture

| File | Role |
|---|---|
| `propr_entry.py` | Core engine (stdlib-only): `api()`, `open_position()`, `watch_and_open()`, `ensure_margin()`, `fetch_mid()` (allMids → l2Book `xyz:` fallback), `canonical_asset()`, `get_max_leverage()`. Also a CLI (`python propr_entry.py …`). |
| `propr_bot.py` | Telegram bot (aiogram 3): command parsers, `/wizard` FSM, notification engine loop (2 s poll), `triggers.json` persistence, `bot.pid` guard, `--engine-only` headless mode. |
| `triggers.json` | Armed client-side trigger entries (created at runtime; gitignored). |
| `.env` | Secrets only: `PROPR_API_KEY`, `TELEGRAM_BOT_TOKEN`, `ALLOWED_USERS` (gitignored). See `.env.example`. |
| `scripts/ProprTraderBot.bat` + `scripts/ProprTraderBot.watchdog.vbs` | Optional Windows autostart / watchdog (edit the placeholder paths). |

## Quickstart

### 1. Install

```bash
git clone https://github.com/your-user/propr-bot.git   # or download the sources
cd propr-bot
python -m venv .venv
# Windows: .venv\Scripts\activate     Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Requires **Python 3.11+**. No API key is needed to try a dry run.

### 2. Configure

```bash
cp .env.example .env
```

Fill in `.env`:

| Variable | Required | Purpose |
|---|---|---|
| `PROPR_API_KEY` | live orders | Propr API key (propr.xyz → Settings → API keys) |
| `TELEGRAM_BOT_TOKEN` | Telegram mode | Token from @BotFather |
| `ALLOWED_USERS` | Telegram mode | Comma-separated numeric Telegram user IDs (find yours with @userinfobot). **Unset or empty ⇒ the bot denies everyone.** |

### 3. Run the bot

```bash
python propr_bot.py            # Telegram bot + notification engine
python propr_bot.py --engine-only   # headless: notifications to stdout, no Telegram
```

> **Running it as a daemon/service (systemd, Task Scheduler, cron)?** Always
> launch the **venv's** `pythonw.exe`/`python` (`.venv\Scripts\pythonw.exe` on
> Windows) — never a bare system interpreter. Services run in a clean
> environment without your shell's `PYTHONPATH`, so a package that "imports
> fine in your terminal" can be invisible to the daemon. `scripts/` has a
> ready-made single-instance launcher + 5-minute watchdog for Windows.

### 4. Run the CLI

```bash
# Market entry, size from risk: 1% of equity at stake if SL hits
python propr_entry.py --asset ETH --side long --sl 3300 --tp 2900 --risk 0.5

# Limit entry with explicit price
python propr_entry.py --asset BTC --side long --entry 95000 --sl 90000 --tp 100000 --risk 1

# Manual quantity (no risk math)
python propr_entry.py --asset BTC --side long --sl 90000 --tp 100000 --qty 0.001

# Dry run — print the exact request JSON, send nothing
python propr_entry.py --asset ETH --side long --sl 3300 --tp 2900 --risk 0.5 --dry

# Trigger watch mode: poll the market, fire the bracket when price crosses
python propr_entry.py --asset ETH --side long --trigger 1900 --trigger-dir below \
    --sl 1850 --tp 1950 --risk 1
```

`--beta` switches to the beta environment; `--no-margin` skips the
isolated-leverage auto-enforce.

## Telegram command reference

All commands work with or without the leading slash (slash-less messages are
routed automatically). Multi-line input is supported — each line is just a
token, so `open ETH long sl 1900 tp 1960` and

```
open ETH
long
sl 1900
tp 1960
tp2 2200
risk 1
```

are equivalent. Optional keys: `entry <price>` (limit entry; default market),
`tp2 <price>` (second take-profit, position splits 50/50), `qty <size>`
(instead of `risk`).

| Command | Description |
|---|---|
| `/status` | Account balance, equity, open positions, resting SL/TP triggers |
| `open ASSET SIDE …` | Open a bracket position (risk-sized) |
| `trigger ASSET SIDE [above\|below] entry PRICE …` | Arm a client-side price-trigger entry |
| `close ASSET PCT` | Market-close a percentage (e.g. `close ETH 35`), `close ETH all` closes everything |
| `cancel ASSET` | Cancel resting SL/TP triggers for an asset |
| `/triggers` | List armed trigger entries |
| `untrigger ASSET` | Remove armed trigger entries for an asset |
| `/wizard` | Guided step-by-step input with buttons |

### Trigger entries

Because propr's API has **no native trigger entry**, the bot implements them
client-side: it polls the Hyperliquid mid every 2 s and fires the full bracket
(market entry + SL/TP) when the level is crossed. The bot must therefore be
**running** for armed triggers to fire. `below` fires when mid ≤ trigger
(default), `above` when mid ≥ trigger — handy for breakout entries:

```
trigger ETH
long
above
entry 1950
sl 1850
tp 2050
tp2 2200
risk 1
```

## How sizing works

1. Equity = `balance + totalUnrealizedPnl + isolatedPositionMargin`.
2. Risk amount = equity × risk% ÷ 100.
3. Quantity = risk amount ÷ distance from entry (or live mid) to SL,
   rounded **down** to the asset's minimum step.
4. The SL/TP/TP2 bracket is submitted as one atomic order group.

If the computed quantity falls below the asset minimum, the order is refused —
tighten the SL or lower the risk.

## References

- Propr API docs: <https://docs.propr.xyz> (also mirrored at
  <https://github.com/XBorgLabs/propr-docs>)
- Hyperliquid public info endpoint: <https://api.hyperliquid.xyz/info>

## Risk disclaimer

**This software is provided "as is", without warranty of any kind.** Trading
cryptocurrency perpetuals on leverage can result in the total loss of your
capital. Nothing in this project is financial advice. You are solely
responsible for:

- the correctness of your API keys and the security of the machine running
  the bot (keys give full trading access to your account),
- reviewing orders before they go live — always test with `--dry` first,
- understanding propr's challenge rules (daily loss limits, drawdown limits)
  before trading on a challenge account.

Never share your `.env` file, API keys, or bot tokens. If a key leaks,
revoke it in your propr settings immediately.

## License

[MIT](LICENSE) — Copyright (c) 2026 Propr Bot contributors.
