"""
Propr Telegram bot - open/close positions and get SL/TP notifications.

Usage:
  python propr_bot.py                # bot + notification engine
  python propr_bot.py --engine-only  # headless engine (prints notifications, no TG)

Env (.env in this dir):
  PROPR_API_KEY=...        (propr API key)
  TELEGRAM_BOT_TOKEN=...   (from @BotFather)
  ALLOWED_USERS=...        (comma-separated telegram user ids; REQUIRED -
                           if unset or empty the bot denies everyone)

Commands:
  /status                     -> account + positions + resting triggers
  open ETH long sl 1900 tp 1960 tp2 2200 risk 1   (or sl: 1900 / tp1: 1960)
  close ETH 35                -> market-close 35% of ETH position (reduceOnly)
  close ETH all               -> close everything
  cancel ETH                  -> cancel resting SL/TP for ETH
"""

import asyncio
import json
import math
import os
import sys
import time
from decimal import Decimal

import propr_entry as pe

HELP = (
    "🤖 <b>Propr Trading Bot</b>\n\n"
    "<b>Easiest: guided wizard</b> — send <code>/wizard</code> and answer step-by-step "
    "(buttons for long/short/below/above).\n\n"
    "<b>Open position (multi-line):</b>\n"
    "<pre>open ETH\nlong\nsl 1900\ntp 1960\ntp2 2200\nrisk 1</pre>\n"
    "Add <code>entry 1920</code> for a limit entry (default: market). "
    "Size auto-computed from risk% (qty = risk ÷ distance to SL). tp2 = half the position on each TP.\n\n"
    "<b>Close:</b>\n"
    "<code>close ETH 35</code> (35% of position) · <code>close ETH all</code>\n\n"
    "<b>Status:</b> <code>/status</code>\n"
    "<b>Cancel triggers:</b> <code>cancel ETH</code>\n\n"
    "<b>Price-trigger entry (fires when price crosses):</b>\n"
    "<pre>trigger ETH\nlong\nentry 1900\nsl 1850\ntp 1950\ntp2 2050\nrisk 1</pre>\n"
    "For breakout entries add <code>above</code> after side (default below: mid &lt;= trigger).\n"
    "<code>/triggers</code> — list armed · <code>untrigger ETH</code> — remove"
)

KEYS = {"sl": "sl", "tp": "tp", "tp1": "tp", "tp2": "tp2", "risk": "risk", "qty": "qty", "entry": "entry"}


def norm_token(t: str) -> str:
    return t.strip().rstrip(":").lower()


def parse_open(text: str) -> dict:
    """Parse 'open ASSET SIDE key val...' (keys: sl, tp/tp1, tp2, risk, qty, entry)."""
    toks = [t for t in text.split() if t.strip()]
    if len(toks) < 2:
        raise ValueError("Format: open ASSET side sl ... (e.g. open ETH long sl 1900 tp 1960 risk 1)")
    asset = pe.canonical_asset(toks[0])  # HIP-3 -> xyz: prefix
    side = toks[1].lower()
    if side not in ("long", "short"):
        raise ValueError("side must be long or short")
    args = {}
    i = 2
    while i < len(toks):
        tok = norm_token(toks[i])
        key = KEYS.get(tok)
        if key is None:
            raise ValueError(f"Unknown key: {toks[i]}")
        val = toks[i + 1] if i + 1 < len(toks) else None
        if val is None:
            raise ValueError(f"Missing value for {tok}")
        args[key] = val
        i += 2
    return {"asset": asset, "side": side, **args}


def fnum(v) -> float:
    """Validate finite float (rejects nan/inf per security baseline)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid number: {v}")
    if not math.isfinite(f) or f <= 0:
        raise ValueError(f"Invalid number: {v}")
    return f


_ACCOUNT_CACHE: dict[str, str | None] = {"id": None}


def acct_base(api_key: str):
    aid = _ACCOUNT_CACHE["id"]
    if not aid:
        aid = pe.get_account_id("https://api.propr.xyz/v1", api_key)
        _ACCOUNT_CACHE["id"] = aid
    return aid, "https://api.propr.xyz/v1"


def get_positions(api_key: str):
    aid, base = acct_base(api_key)
    code, d = pe.api(base, f"/accounts/{aid}/positions?status=open", api_key=api_key)
    if code != 200:
        raise RuntimeError(f"positions {code}")
    return [p for p in d.get("data", []) if p.get("quantity", "0") != "0"]


def get_open_triggers(api_key: str):
    aid, base = acct_base(api_key)
    code, d = pe.api(base, f"/accounts/{aid}/orders?limit=30", api_key=api_key)
    if code != 200:
        raise RuntimeError(f"orders {code}")
    return [o for o in d.get("data", [])
            if o["status"] in ("pending", "open") and o["type"] in
            ("stop_market", "stop_limit", "take_profit_market", "take_profit_limit")]


def format_status(api_key: str) -> str:
    aid, base = acct_base(api_key)
    code, a = pe.api(base, f"/accounts/{aid}", api_key=api_key)
    if code != 200:
        return f"Account fetch failed ({code})"
    equity = (Decimal(str(a.get("balance", 0)))
              + Decimal(str(a.get("totalUnrealizedPnl", 0)))
              + Decimal(str(a.get("isolatedPositionMargin", 0))))
    lines = [f"💰 Balance: {a.get('balance')} · Equity: {equity}"]
    pos = get_positions(api_key)
    if pos:
        for p in pos:
            lines.append(f"📈 {p['asset']} {p['positionSide']} qty={p['quantity']} "
                         f"entry={p['entryPrice']} mark={p['markPrice']} uPnL={p['unrealizedPnl']}")
    else:
        lines.append("📭 No open positions")
    trig = get_open_triggers(api_key)
    for o in trig:
        lines.append(f"🔒 {o['type']} {o['asset']} @ {o.get('triggerPrice')} qty={o['quantity']}")
    return "\n".join(lines)


def do_open(args: dict, dry: bool = False) -> str:
    # validate ALL numeric input up front (rejects nan/inf cleanly)
    for k in ("sl", "tp", "tp2", "risk", "qty", "entry"):
        if args.get(k) is not None:
            args[k] = str(fnum(args[k]))
    o = pe.open_position(
        args["asset"], args["side"], args["sl"], args["tp"],
        args.get("tp2"), args.get("risk") and fnum(args["risk"]),
        args.get("qty"), None, None, dry=dry,
    )
    lines = [f"SIZING: equity={o['equity']} risk_amt={o['risk_amt']} ref={o['ref']} qty={o['qty']}"]
    if o.get("margin_note"):
        lines.append(o["margin_note"])
    if o["dry"]:
        return "\n".join(lines + ["[DRY - nothing sent]"])
    for ord_ in o["result"]:
        lines.append(f"✅ {ord_['type']} {ord_['side']} qty={ord_['quantity']} "
                     f"trig={ord_.get('triggerPrice') or '-'} -> {ord_['status']}")
    return "\n".join(lines)


def do_close(api_key: str, asset: str, pct) -> str:
    pos = get_positions(api_key)
    p = next((x for x in pos if pe.sym_of(x["asset"]) == pe.sym_of(asset)), None)
    if not p:
        return f"No open {asset} position found"
    side = "sell" if p["positionSide"] == "long" else "buy"
    pos_side = p["positionSide"]
    if pct >= 100:
        qty = p["quantity"]
    else:
        qty_d = Decimal(p["quantity"]) * Decimal(str(pct)) / 100
        qty = str(pe.round_down_qty(qty_d, p["asset"]))
    aid, base = acct_base(api_key)
    order = {
        "intentId": pe.ulid(), "exchange": "hyperliquid", "type": "market",
        "side": side, "positionSide": pos_side, "productType": "perp",
        "timeInForce": "IOC", "asset": p["asset"], "base": p["asset"], "quote": "USDC",
        "quantity": qty, "reduceOnly": True, "closePosition": pct >= 100,
    }
    code, res = pe.api(base, f"/accounts/{aid}/orders", api_key=api_key,
                       payload={"orderGroupId": pe.ulid(), "orders": [order]})
    if code not in (200, 201):
        return f"Error: {code} {res}"
    o = res["data"][0]
    out = f"🟢 Closed {pct}% of {p['asset']}: qty={qty} -> {o['status']}"
    if pct < 100:
        out += "\n⚠️ Existing SL/TP triggers are still resting — if size changed, use cancel + re-arm"
    else:
        out += "\n🧹 Cancelling remaining triggers..."
        cancel_open_triggers(api_key, asset)
    return out


def cancel_open_triggers(api_key: str, asset: str) -> str:
    aid, base = acct_base(api_key)
    code, d = pe.api(base, f"/accounts/{aid}/orders?limit=30", api_key=api_key)
    if code != 200:
        return f"Error: {code}"
    out = []
    for o in d.get("data", []):
        if o["status"] in ("pending", "open") and pe.sym_of(o["asset"]) == pe.sym_of(asset):
            code2, _ = pe.api(base, f"/accounts/{aid}/orders/{o['orderId']}/cancel",
                              api_key=api_key, payload={})
            out.append(f"🗑 {o['type']} @ {o.get('triggerPrice')} -> {'OK' if code2 in (200, 201) else code2}")
    return "\n".join(out) or f"No open triggers for {asset}"


# ---------- pending trigger entries (persisted) ----------
TRIGGERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "triggers.json")


def load_triggers() -> list[dict]:
    try:
        return json.load(open(TRIGGERS_FILE, encoding="utf-8"))
    except Exception:
        return []


def save_triggers(triggers: list[dict]):
    tmp = TRIGGERS_FILE + ".tmp"
    json.dump(triggers, open(tmp, "w", encoding="utf-8"), indent=1)
    os.replace(tmp, TRIGGERS_FILE)


def remove_trigger(uid: str):
    save_triggers([t for t in load_triggers() if t.get("uid") != uid])


def parse_trigger(text: str) -> dict:
    """Parse multi-line/linear trigger: 'ASSET side [above|below] [entry PRICE] sl ... tp ...'.
    Supports both: 'entry 1900' keyword and legacy positional price."""
    toks = [t for t in text.split() if t.strip()]
    if len(toks) < 4:
        raise ValueError("Format: trigger ASSET side [above|below] entry PRICE sl ... "
                         "(e.g. trigger ETH long entry 1900 sl 1850 tp 1950 risk 1)")
    asset = pe.canonical_asset(toks[0])
    side = toks[1].lower()
    if side not in ("long", "short"):
        raise ValueError("side must be long or short")
    i, dir_ = 2, "below"
    if toks[i].lower() in ("above", "below"):
        dir_ = toks[i].lower()
        i += 1
    args = {}
    # legacy positional price (no 'entry' keyword)
    if i < len(toks) and norm_token(toks[i]) not in KEYS:
        try:
            fnum(toks[i])
            args["trigger"] = toks[i]
            i += 1
        except ValueError:
            pass
    while i < len(toks):
        tok = norm_token(toks[i])
        key = KEYS.get(tok)
        if key is None:
            raise ValueError(f"Unknown key: {toks[i]}")
        val = toks[i + 1] if i + 1 < len(toks) else None
        if val is None:
            raise ValueError(f"Missing value for {tok}")
        args[key] = val
        i += 2
    if "entry" in args:
        args["trigger"] = args.pop("entry")
    for k in ("trigger", "sl", "tp", "tp2", "risk", "qty"):
        if args.get(k) is not None:
            args[k] = str(fnum(args[k]))
    if "trigger" not in args:
        raise ValueError("entry PRICE is required (e.g. 'entry 1900')")
    if "sl" not in args or "tp" not in args:
        raise ValueError("sl and tp are required")
    if "risk" not in args and "qty" not in args:
        raise ValueError("risk or qty is required")
    return {"asset": asset, "side": side, "dir": dir_, **args}


async def check_triggers(api_key: str, notify) -> None:
    """Engine hook: fire any armed trigger whose level has been crossed."""
    triggers = load_triggers()
    if not triggers:
        return
    code, data = await asyncio.to_thread(pe.api, "https://api.hyperliquid.xyz", "/info",
                                         None, {"type": "allMids"})
    mids = data if code == 200 else {}
    for t in triggers:
        try:
            sym = t["asset"].split(":")[-1]
            if sym in mids:
                mid = Decimal(str(mids[sym]))
            else:
                mid = await asyncio.to_thread(pe.fetch_mid, t["asset"])  # HIP-3 -> l2Book
            crossed = (mid <= Decimal(t["trigger"])) if t.get("dir", "below") == "below" \
                else (mid >= Decimal(t["trigger"]))
            if not crossed:
                continue
            msg = do_open(t)
            await notify(f"🔥 TRIGGER FIRED — {t['asset']} {t['side']} "
                         f"{t.get('dir', 'below')} {t['trigger']} (mid={mid})\n{msg}")
            remove_trigger(t["uid"])
        except Exception as e:
            await notify(f"❌ Trigger {t.get('asset')} failed: {e}")
            remove_trigger(t["uid"])


# ---------- aiogram handlers ----------
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

# Access control: ALLOWED_USERS env drives who can use the bot AND who gets
# notifications. Unset or empty => deny everyone (fail closed).
_ALLOWED_RAW = os.environ.get("ALLOWED_USERS", "")
ALLOWED = {int(x) for x in _ALLOWED_RAW.split(",") if x.strip()}
if not ALLOWED:
    print("[security] ALLOWED_USERS is unset or empty - DENYING ALL users. "
          "Set ALLOWED_USERS in .env to comma-separated Telegram user IDs "
          "(numeric IDs, find yours with @userinfobot).")
THROTTLE: dict[int, float] = {}

dp = Dispatcher(storage=MemoryStorage())


def allowed(user_id: int) -> bool:
    return user_id in ALLOWED


def throttled(user_id: int, secs: float = 2.0) -> bool:
    now = time.time()
    if now - THROTTLE.get(user_id, 0) < secs:
        return True
    THROTTLE[user_id] = now
    return False


async def reply(m: Message, text: str, kb: InlineKeyboardMarkup | None = None):
    try:
        await m.answer(text, reply_markup=kb)
    except Exception:
        pass


@dp.message(Command("start", "help"))
async def cmd_help(m: Message):
    if not allowed(m.from_user.id):
        await reply(m, "⛔ Access denied")
        return
    await reply(m, HELP)


@dp.message(Command("status"))
async def cmd_status(m: Message):
    if not allowed(m.from_user.id):
        await reply(m, "⛔")
        return
    if throttled(m.from_user.id):
        return
    try:
        await reply(m, await asyncio.to_thread(format_status, os.environ["PROPR_API_KEY"]))
    except Exception as e:
        await reply(m, f"❌ {e}")


@dp.message(Command("open"))
async def cmd_open(m: Message):
    if not allowed(m.from_user.id):
        return
    if throttled(m.from_user.id):
        return
    try:
        parts = m.text.split(maxsplit=1)
        args = await asyncio.to_thread(parse_open, parts[1] if len(parts) > 1 else "")
        await reply(m, f"⏳ Opening {args['asset']} {args['side']} ...")
        msg = await asyncio.to_thread(do_open, args)
    except Exception as e:
        msg = f"❌ {e}"
    await reply(m, msg)


@dp.message(Command("close"))
async def cmd_close(m: Message):
    if not allowed(m.from_user.id):
        return
    if throttled(m.from_user.id):
        return
    try:
        toks = m.text.split()
        if len(toks) < 3:
            raise ValueError("Format: close ETH 35 or close ETH all")
        asset, pct_tok = pe.norm_asset(toks[1]), toks[2]
        pct = 100 if pct_tok.lower() in ("all", "100") else fnum(pct_tok)
        if not (0 < pct <= 100):
            raise ValueError("Percent must be between 1 and 100")
        await reply(m, f"⏳ Closing {pct}% of {asset} ...")
        msg = await asyncio.to_thread(do_close, os.environ["PROPR_API_KEY"], asset, pct)
    except Exception as e:
        msg = f"❌ {e}"
    await reply(m, msg)


@dp.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    if not allowed(m.from_user.id):
        return
    toks = m.text.split()
    wiz = await state.get_state()
    if len(toks) < 2 and wiz:  # bare /cancel mid-wizard -> abort it (before throttle)
        await state.clear()
        await reply(m, "🚫 Wizard cancelled.")
        return
    if throttled(m.from_user.id):
        return
    try:
        if len(toks) < 2:
            raise ValueError("Format: cancel ETH")
        msg = await asyncio.to_thread(cancel_open_triggers,
                                      os.environ["PROPR_API_KEY"], pe.norm_asset(toks[1]))
        if wiz:  # non-bare /cancel mid-wizard also exits the wizard
            await state.clear()
            await reply(m, msg + "\n\n🚫 Wizard cancelled.")
            return
    except Exception as e:
        msg = f"❌ {e}"
    await reply(m, msg)


def arm_trigger(text: str) -> tuple[dict, Decimal]:
    """Parse + validate + persist a trigger; returns (trigger, current mid)."""
    t = parse_trigger(text)
    mid = pe.fetch_mid(t["asset"])
    crossed = (mid <= Decimal(t["trigger"])) if t["dir"] == "below" \
        else (mid >= Decimal(t["trigger"]))
    if crossed:
        raise ValueError(f"Level already crossed (mid={mid}, {t['dir']} {t['trigger']}) — "
                         "use open instead")
    t["uid"] = pe.ulid()
    t["created"] = time.strftime("%Y-%m-%d %H:%M:%S")
    triggers = load_triggers()
    triggers.append(t)
    save_triggers(triggers)
    return t, mid


@dp.message(F.text, ~F.text.startswith("/"), StateFilter(None))
async def cmd_plain_text(m: Message):
    """Route slash-less commands: 'trigger ETH\nlong\nentry 1900...' == '/trigger ...'.
    StateFilter(None) = only when NO wizard is active (FSM handlers own the
    conversation during a wizard). Filters are separate args — combining a
    MagicFilter with BaseFilter via '&' CRASHES ('bool & StateFilter')."""
    if not allowed(m.from_user.id):
        return
    raw_first = m.text.split(maxsplit=1)[0].lstrip("/")
    first = raw_first.lower()
    fn = {"open": cmd_open, "trigger": cmd_trigger, "close": cmd_close,
          "status": cmd_status, "triggers": cmd_triggers,
          "untrigger": cmd_untrigger, "start": cmd_help, "help": cmd_help}.get(first)
    if fn:
        # Message is pydantic-frozen: copy with the "/" prefix instead of mutating
        routed = m.model_copy(update={"text": "/" + m.text.lstrip("/")})
        try:
            await fn(routed)
        except Exception as e:
            print(f"[router] ERROR: {e}")
            try:
                await reply(m, f"❌ {e}")
            except Exception:
                pass
    elif any(c.isupper() for c in raw_first):
        # looks like a ticker but no command word (e.g. 'ETH long above ...')
        await reply(m, "I don't see a command word — start with <code>open</code>, "
                       "<code>trigger</code>, <code>close</code> or <code>cancel</code>.\n"
                       "Example:\n<pre>trigger ETH\nlong\nabove\nentry 1900\nsl 1850\ntp 1950\nrisk 0.5</pre>")


@dp.message(Command("trigger"))
async def cmd_trigger(m: Message):
    if not allowed(m.from_user.id):
        return
    if throttled(m.from_user.id):
        return
    try:
        parts = m.text.split(maxsplit=1)
        rest = parts[1] if len(parts) > 1 else ""
        if not rest.strip():
            raise ValueError("Format:\n<pre>trigger ETH\nlong\nentry 1900\nsl 1850\ntp 1950\ntp2 2050\nrisk 1</pre>")
        t, mid = await asyncio.to_thread(arm_trigger, rest)
        print(f"[trigger] ARMED {t['asset']} {t['side']} {t['dir']} {t['trigger']}")
        await reply(m,
            f"🎯 <b>Trigger ARMED</b>\n"
            f"{t['asset']} {t['side']} · <b>{t['dir'].upper()}</b> {t['trigger']}\n"
            f"SL {t['sl']} · TP {t['tp']}" + (f" · TP2 {t['tp2']}" if "tp2" in t else "") +
            (f" · risk {t['risk']}%" if "risk" in t else f" · qty {t['qty']}") +
            f"\nnow: {mid} — fires when mid {'≤' if t['dir'] == 'below' else '≥'} {t['trigger']}."
            f"\n🔔 You'll get a notification here the moment it fires.")
    except Exception as e:
        print(f"[trigger] ERROR: {e}")
        await reply(m, f"❌ {e}")


@dp.message(Command("triggers"))
async def cmd_triggers(m: Message):
    if not allowed(m.from_user.id):
        return
    if throttled(m.from_user.id):
        return
    armed = load_triggers()
    if not armed:
        await reply(m, "📭 No armed triggers")
        return
    lines = ["🎯 Armed triggers:"]
    for t in armed:
        lines.append(f"• {t['asset']} {t['side']} {t.get('dir', 'below')} {t['trigger']} "
                     f"(SL {t['sl']} / TP {t['tp']} / risk {t.get('risk', 'qty')})")
    await reply(m, "\n".join(lines))


# ---------- guided input wizard (FSM) ----------

class Wizard(StatesGroup):
    mode = State()    # open | trigger
    asset = State()
    side = State()
    dir_ = State()
    entry = State()
    sl = State()
    tp = State()
    tp2 = State()
    risk = State()
    confirm = State()


def kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


@dp.message(Command("wizard"))
async def cmd_wizard(m: Message, state: FSMContext):
    if not allowed(m.from_user.id):
        return
    await state.clear()
    await state.set_state(Wizard.mode)  # REQUIRED: callbacks filter on this state
    await reply(m, "🧙 <b>Guided input</b>\nWhat do you want to do?",
                kb=kb([("🟢 Open position", "w:open"), ("🎯 Trigger entry", "w:trigger")]))


@dp.callback_query(F.data.in_({"w:open", "w:trigger"}), Wizard.mode)
async def cb_wiz_mode(c: CallbackQuery, state: FSMContext):
    await c.answer()
    mode = "open" if c.data == "w:open" else "trigger"
    await state.update_data(mode=mode)
    await state.set_state(Wizard.asset)
    await c.message.answer(f"🧙 <b>{'Open' if mode == 'open' else 'Trigger'}</b>\n"
                           f"Step 1 — send the asset (e.g. <code>ETH</code>, <code>BTC</code>, "
                           f"<code>xyz:AAPL</code>):")


@dp.message(Wizard.mode, F.text)
async def wiz_mode_text(m: Message, state: FSMContext):
    """Typing instead of tapping a button mid-wizard -> re-prompt with buttons."""
    await reply(m, "Tap a button below 👇",
                kb=kb([("🟢 Open position", "w:open"), ("🎯 Trigger entry", "w:trigger")]))


@dp.message(Wizard.asset, F.text)
async def wiz_asset(m: Message, state: FSMContext):
    try:
        asset = await asyncio.to_thread(pe.canonical_asset, m.text.strip().split()[0])
    except Exception as e:
        await reply(m, f"❌ {e}\nSend the asset again:")
        return
    await state.update_data(asset=asset)
    await state.set_state(Wizard.side)
    await reply(m, f"Side for <b>{asset}</b>?", kb=kb([("🟢 Long", "s:long"), ("🔴 Short", "s:short")]))


@dp.callback_query(F.data.in_({"s:long", "s:short"}), Wizard.side)
async def cb_wiz_side(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.update_data(side=c.data.split(":")[1])
    data = await state.get_data()
    if data["mode"] == "trigger":
        await state.set_state(Wizard.dir_)
        await c.message.answer("Direction?\n<b>below</b> = fires when price falls TO the level · "
                               "<b>above</b> = fires when price rises TO it.",
                               reply_markup=kb([("⬇️ Below", "d:below"), ("⬆️ Above", "d:above")]))
    else:
        await state.set_state(Wizard.entry)
        await c.message.answer("Entry price? Send a number (limit entry) or <code>-</code> for market:")


@dp.callback_query(F.data.in_({"d:below", "d:above"}), Wizard.dir_)
async def cb_wiz_dir(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.update_data(dir=c.data.split(":")[1])
    await state.set_state(Wizard.entry)
    await c.message.answer("Entry (trigger) price — the level that fires the entry:")


async def _wiz_num(m: Message, state: FSMContext, key: str, next_state, prompt: str, optional: bool = False):
    text = m.text.strip()
    if text in ("-", "skip"):
        if optional:
            await state.update_data(**{key: None})
        else:
            await reply(m, "❌ Required — send a number:")
            return
    else:
        try:
            await state.update_data(**{key: str(fnum(text))})
        except ValueError:
            await reply(m, f"❌ Not a valid number: <code>{text}</code>. Try again:")
            return
    if next_state is not None:
        await state.set_state(next_state)
    await reply(m, prompt)


@dp.message(Wizard.entry, F.text)
async def wiz_entry(m: Message, state: FSMContext):
    data = await state.get_data()
    if data["mode"] == "trigger":
        await _wiz_num(m, state, "entry", Wizard.sl, "Stop-loss price?")
    else:
        await _wiz_num(m, state, "entry", Wizard.sl, "Stop-loss price?", optional=True)


@dp.message(Wizard.sl, F.text)
async def wiz_sl(m: Message, state: FSMContext):
    await _wiz_num(m, state, "sl", Wizard.tp, "Take-profit price?")


@dp.message(Wizard.tp, F.text)
async def wiz_tp(m: Message, state: FSMContext):
    await _wiz_num(m, state, "tp", Wizard.tp2,
                   "TP2 price? (optional — <code>-</code> to skip; position splits 50/50)", optional=True)


@dp.message(Wizard.tp2, F.text)
async def wiz_tp2(m: Message, state: FSMContext):
    await _wiz_num(m, state, "tp2", Wizard.risk,
                   "Risk %? (optional — <code>-</code> for 1%)", optional=True)


@dp.message(Wizard.risk, F.text)
async def wiz_risk(m: Message, state: FSMContext):
    text = m.text.strip()
    if text in ("-", "skip"):
        await state.update_data(risk="1")
    else:
        try:
            await state.update_data(risk=str(fnum(text)))
        except ValueError:
            await reply(m, "❌ Not a valid number. Send risk % or <code>-</code>:")
            return
    data = await state.get_data()
    lines = [f"🧾 <b>Review {'OPEN' if data['mode'] == 'open' else 'TRIGGER'}</b>",
             f"Asset: <b>{data['asset']}</b> · {data['side']}"]
    if data["mode"] == "trigger":
        lines.append(f"Direction: <b>{data['dir']}</b> · entry {data['entry']}")
    elif data.get("entry"):
        lines.append(f"Entry (limit): {data['entry']}")
    else:
        lines.append("Entry: market")
    lines += [f"SL: {data['sl']} · TP: {data['tp']}",
              f"TP2: {data['tp2'] or '—'} · risk: {data['risk']}%",
              "\nConfirm?"]
    await state.set_state(Wizard.confirm)
    await reply(m, "\n".join(lines), kb=kb([("✅ Confirm", "c:yes"), ("🚫 Cancel", "c:no")]))


@dp.callback_query(F.data.in_({"c:yes", "c:no"}), Wizard.confirm)
async def cb_wiz_confirm(c: CallbackQuery, state: FSMContext):
    await c.answer()
    data = await state.get_data()
    if c.data == "c:no":
        await state.clear()
        await c.message.answer("🚫 Cancelled.")
        return
    try:
        if data["mode"] == "trigger":
            text = (f"{data['asset']} {data['side']} {data['dir']} entry {data['entry']} "
                    f"sl {data['sl']} tp {data['tp']}"
                    + (f" tp2 {data['tp2']}" if data.get("tp2") else "")
                    + f" risk {data['risk']}")
            t, mid = await asyncio.to_thread(arm_trigger, text)
            await c.message.answer(
                f"🎯 <b>Trigger ARMED</b>\n"
                f"{t['asset']} {t['side']} · <b>{t['dir'].upper()}</b> {t['trigger']}\n"
                f"SL {t['sl']} · TP {t['tp']}" + (f" · TP2 {t['tp2']}" if "tp2" in t else "") +
                f" · risk {t['risk']}%\n"
                f"now: {mid} — fires when mid {'≤' if t['dir'] == 'below' else '≥'} {t['trigger']}.\n"
                f"🔔 You'll get a notification here the moment it fires.")
        else:
            args = {k: data[k] for k in ("asset", "side", "sl", "tp") if k in data}
            if data.get("tp2"):
                args["tp2"] = data["tp2"]
            if data.get("risk"):
                args["risk"] = data["risk"]
            if data.get("entry"):
                args["entry"] = data["entry"]
            msg = await asyncio.to_thread(do_open, args)
            await c.message.answer(msg)
    except Exception as e:
        print(f"[wizard] ERROR: {e}")
        await c.message.answer(f"❌ {e}")
    await state.clear()


@dp.message(Command("untrigger"))
async def cmd_untrigger(m: Message):
    if not allowed(m.from_user.id):
        return
    if throttled(m.from_user.id):
        return
    try:
        toks = m.text.split()
        if len(toks) < 2:
            raise ValueError("Format: untrigger ETH")
        asset = pe.norm_asset(toks[1])
        before = len(load_triggers())
        save_triggers([t for t in load_triggers() if pe.sym_of(t["asset"]) != pe.sym_of(asset)])
        removed = before - len(load_triggers())
        await reply(m, f"🗑 Removed {removed} trigger(s) for {asset}")
    except Exception as e:
        await reply(m, f"❌ {e}")


# ---------- notification engine ----------
SEEN: dict[str, str] = {}  # orderId -> status
_baseline_done = [False]
POLL_SECS = 2


async def engine_loop(notify):
    """Poll propr orders; notify when a trigger order fills (SL/TP hit)."""
    api_key = os.environ.get("PROPR_API_KEY", "")
    if not api_key:
        print("[engine] PROPR_API_KEY missing, engine off")
        return
    while True:
        try:
            aid, base = acct_base(api_key)
            code, d = await asyncio.to_thread(pe.api, base,
                                              f"/accounts/{aid}/orders?limit=30", api_key)
            if code == 200:
                orders = d.get("data", [])
                if not _baseline_done[0]:
                    # first poll: seed state, don't notify old fills
                    for o in orders:
                        SEEN[o["orderId"]] = o["status"]
                    _baseline_done[0] = True
                    print(f"[engine] baseline: {len(orders)} orders tracked")
                for o in orders:
                    oid, status, otype = o["orderId"], o["status"], o["type"]
                    prev = SEEN.get(oid)
                    if otype in ("stop_market", "stop_limit", "take_profit_market", "take_profit_limit") \
                            and status == "filled" and prev != "filled":
                        tcode, td = await asyncio.to_thread(pe.api, base,
                                                            f"/accounts/{aid}/trades?orderId={oid}",
                                                            api_key)
                        pnl = price = None
                        if tcode == 200 and td.get("data"):
                            t = td["data"][0]
                            pnl, price = t.get("realizedPnl"), t.get("price")
                        kind = "🛑 SL" if otype.startswith("stop") else "🎯 TP"
                        msg = (f"{kind} HIT — {o['asset']} {o['positionSide']}\n"
                               f"Price: {price or o.get('triggerPrice')} | Size: {o['quantity']}\n"
                               f"P&L: {pnl or '?'} USDC")
                        await notify(msg)
                        print(f"[engine] {msg.replace(chr(10), ' | ')}")
                    SEEN[oid] = status
                # prune seen map
                for oid in list(SEEN):
                    if all(o["orderId"] != oid for o in orders):
                        del SEEN[oid]
                # fire any armed price-trigger entries
                await check_triggers(api_key, notify)
        except Exception as e:
            print(f"[engine] {e}")
        await asyncio.sleep(POLL_SECS)


async def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    engine_only = "--engine-only" in sys.argv

    if engine_only:
        async def notify(msg):
            print(f"[notify] {msg}")
        await engine_loop(notify)
        return

    if not token:
        print("TELEGRAM_BOT_TOKEN not set in .env (get one from @BotFather). "
              "Engine-only: python propr_bot.py --engine-only")
        return

    bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    async def tg_notify(msg: str):
        for uid in ALLOWED:
            try:
                await bot.send_message(uid, msg)
            except Exception as e:
                print(f"[notify fail {uid}] {e}")

    await bot.delete_webhook(drop_pending_updates=True)
    engine_task = asyncio.create_task(engine_loop(tg_notify))
    try:
        while True:
            try:
                await dp.start_polling(bot)
            except Exception as e:
                # never let a network blip kill the daemon — Telegram queues
                # undelivered updates for 24h, so nothing is lost while down
                print(f"[main] polling died ({e!r}) — restarting in 5s...")
                await asyncio.sleep(5)
    finally:
        engine_task.cancel()


if __name__ == "__main__":
    pe.load_env()
    PID_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.pid")
    try:
        with open(PID_FILE, "w") as f:
            f.write(str(os.getpid()))
        asyncio.run(main())
    finally:
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
