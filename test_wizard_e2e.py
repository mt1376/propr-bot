#!/usr/bin/env python3
"""Dispatcher-level e2e integration test for propr_bot.py (Propr Telegram bot).

Runs against the REAL module-level Dispatcher and handlers with a FAKE aiogram
session (BaseSession subclass) - no Telegram API is contacted. Hyperliquid
public market data (allMids) IS contacted via propr_entry (canonical_asset /
fetch_mid) - that is the production data path for arming decisions.

Covers:
  1. FULL guided wizard flow (/wizard -> w:trigger -> BTC -> s:long -> d:above
     -> entry/sl/tp -> '-' tp2 skip -> risk -> review -> c:yes arm attempt).
  2. REGRESSION: slash-less plain text routing with NO wizard state
     (command-word hint for 'Aster ...', arm attempt for 'trigger BTC ...').
  3. NO exception may propagate out of dp.feed_update for any update.

Does NOT modify propr_bot.py. Trigger persistence is redirected to a temp file
so the live triggers.json is never touched.

Usage: python test_wizard_e2e.py   (exit code 0 = all cases passed)
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timezone

PROPR_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROPR_DIR)

import os
os.environ["ALLOWED_USERS"] = "123456789"  # fail-closed bot needs the test user allowed

import propr_bot  # noqa: E402  (registers handlers on the module-level dp)

# Redirect trigger persistence away from the live triggers.json
_TMP = tempfile.mkdtemp(prefix="propr_test_")
propr_bot.TRIGGERS_FILE = os.path.join(_TMP, "triggers.json")

from aiogram import Bot  # noqa: E402
from aiogram.client.default import DefaultBotProperties  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.enums import ParseMode  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

USER_ID = 123456789
CHAT_ID = 123456789
USER = User(id=USER_ID, is_bot=False, first_name="Tester")
CHAT = Chat(id=CHAT_ID, type="private")


class FakeSession(BaseSession):
    """Records every outgoing API call; returns minimal successful results."""

    def __init__(self):
        super().__init__()
        self.calls = []  # list of (api_method_name, text)
        self._mid = 1000

    async def make_request(self, bot, method, timeout=None):
        name = method.__api_method__
        text = getattr(method, "text", None)
        self.calls.append((name, text))
        if name == "sendMessage":
            self._mid += 1
            m = Message(
                message_id=self._mid,
                date=datetime.now(timezone.utc),
                chat=Chat(id=method.chat_id, type="private"),
                from_user=USER,
                text=text,
            )
            object.__setattr__(m, "_bot", bot)  # bound for any follow-up .answer()
            return m
        return True  # answerCallbackQuery and any other method

    async def close(self):
        pass

    async def stream_content(self, url, headers=None, timeout=30,
                             chunk_size=65536, raise_for_status=True):
        return
        yield b""


def mk_msg(text, mid):
    return Message(message_id=mid, date=datetime.now(timezone.utc),
                   chat=CHAT, from_user=USER, text=text)


def mk_cq(data, mid):
    return CallbackQuery(
        id=f"cb{mid}", from_user=USER, chat_instance="ci", data=data,
        message=Message(message_id=mid, date=datetime.now(timezone.utc),
                        chat=CHAT, from_user=USER, text="cb"),
    )


def send_texts(calls):
    return [t for name, t in calls if name == "sendMessage" and t is not None]


async def feed(bot, update, label):
    """Feed one update through the real dispatcher. Returns (send_texts, exc)."""
    propr_bot.THROTTLE.clear()  # reset per-user rate limiter between updates
    fake.calls.clear()          # clear outgoing call log between updates
    exc = None
    try:
        await propr_bot.dp.feed_update(bot, update)
    except Exception as e:  # noqa: BLE001 - the whole point: nothing may escape
        exc = e
    return send_texts(fake.calls), exc


RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))
    return bool(cond)


async def main():
    global fake
    fake = FakeSession()
    bot = Bot(token="123456789:TEST_ONLY", session=fake,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    state_key = StorageKey(bot_id=int(bot.id), chat_id=CHAT_ID, user_id=USER_ID)
    all_ok = True
    mid = 1
    upd_id = 1

    def upd(**kw):
        nonlocal upd_id
        u = Update(update_id=upd_id, **kw)
        upd_id += 1
        return u

    def bump():
        nonlocal mid
        mid += 1
        return mid

    # ============ CASE 1: full guided wizard ============
    print("== CASE 1: full wizard flow ==")

    # 1. /wizard
    texts, exc = await feed(bot, upd(message=mk_msg("/wizard", mid)), "/wizard")
    all_ok &= check("1a /wizard -> 'Guided input'",
                    exc is None and any("Guided input" in t for t in texts),
                    f"exc={exc!r} texts={texts!r}")

    # 2. callback w:trigger -> Step 1
    texts, exc = await feed(bot, upd(callback_query=mk_cq("w:trigger", bump())), "w:trigger")
    all_ok &= check("1b w:trigger -> 'Step 1'",
                    exc is None and any("Step 1" in t for t in texts),
                    f"exc={exc!r} texts={texts!r}")

    # 3. asset 'BTC' -> 'Side for ...' (CRITICAL: NOT the command-word hint)
    texts, exc = await feed(bot, upd(message=mk_msg("BTC", bump())), "BTC")
    ok = (exc is None
          and any("Side for" in t for t in texts)
          and not any("command word" in t for t in texts))
    all_ok &= check("1c BTC -> 'Side for' (NOT command-word hint)", ok,
                    f"exc={exc!r} texts={texts!r}")

    # 4. side long
    texts, exc = await feed(bot, upd(callback_query=mk_cq("s:long", bump())), "s:long")
    all_ok &= check("1d s:long -> Direction prompt",
                    exc is None and any("Direction" in t for t in texts),
                    f"exc={exc!r} texts={texts!r}")

    # 5. direction above
    texts, exc = await feed(bot, upd(callback_query=mk_cq("d:above", bump())), "d:above")
    all_ok &= check("1e d:above -> entry prompt",
                    exc is None and any("Entry" in t for t in texts),
                    f"exc={exc!r} texts={texts!r}")

    # 6-9. entry / sl / tp / tp2-skip
    for step, val, expect in [
        ("entry", "0.610552", "Stop-loss"),
        ("sl", "0.605054", "Take-profit"),
        ("tp", "0.622623", "TP2 price"),
        ("tp2 skip", "-", "Risk"),
    ]:
        texts, exc = await feed(bot, upd(message=mk_msg(val, bump())), f"num {step}")
        all_ok &= check(f"1f {step} '{val}' -> prompt with '{expect}'",
                        exc is None and any(expect in t for t in texts),
                        f"exc={exc!r} texts={texts!r}")

    # 10. risk -> review
    texts, exc = await feed(bot, upd(message=mk_msg("0.5", bump())), "risk 0.5")
    all_ok &= check("1g risk -> 'Review TRIGGER'",
                    exc is None and any("Review TRIGGER" in t for t in texts),
                    f"exc={exc!r} texts={texts!r}")

    # 11. confirm -> arm attempt (ARMED or legit refusal, e.g. level crossed)
    texts, exc = await feed(bot, upd(callback_query=mk_cq("c:yes", bump())), "c:yes")
    ok = exc is None and bool(texts) and any(
        ("Trigger ARMED" in t) or ("crossed" in t) or ("❌" in t) for t in texts)
    all_ok &= check("1h c:yes -> arm attempt reply (ARMED or crossed-refusal)", ok,
                    f"exc={exc!r} texts={texts!r}")

    # wizard state must be cleared after confirm
    st = await propr_bot.dp.storage.get_state(state_key)
    all_ok &= check("1i wizard state cleared after confirm", st is None, f"state={st!r}")

    # ============ CASE 2: regression - plain-text routing, NO wizard ============
    print("== CASE 2: slash-less plain text routing (no wizard state) ==")
    await propr_bot.dp.storage.set_state(state_key, None)  # belt & braces

    # a) ticker-ish text with no command word -> command-word hint
    texts, exc = await feed(
        bot, upd(message=mk_msg("Aster long above entry 0.610552 sl 0.605054 "
                                "tp 0.622623 tp2 0.640445 risk 0.5", bump())),
        "plain 'Aster ...'")
    all_ok &= check("2a 'Aster ...' -> command-word hint",
                    exc is None and any("command word" in t for t in texts),
                    f"exc={exc!r} texts={texts!r}")

    # b) plain 'trigger ...' -> routed to cmd_trigger, arm attempt reply
    texts, exc = await feed(
        bot, upd(message=mk_msg("trigger BTC long above entry 100000 sl 99000 "
                                "tp 110000 risk 0.5", bump())),
        "plain 'trigger BTC ...'")
    ok = exc is None and bool(texts) and any(
        ("Trigger ARMED" in t) or ("crossed" in t) or ("❌" in t) for t in texts)
    all_ok &= check("2b 'trigger BTC ...' -> arm attempt reply (no crash)", ok,
                    f"exc={exc!r} texts={texts!r}")

    # ============ CASE 3: non-text safety + new fixes ============
    print("== CASE 3: non-text messages + cancel/re-prompt fixes ==")

    def mk_photo(mid):
        from aiogram.types import PhotoSize
        return Message(message_id=mid, date=datetime.now(timezone.utc),
                       chat=CHAT, from_user=USER,
                       photo=[PhotoSize(file_id="p", file_unique_id="p",
                                        width=1, height=1)])

    # a) photo mid-wizard -> must NOT crash, no reply (F.text guard)
    await propr_bot.dp.storage.set_state(state_key, propr_bot.Wizard.asset.state)
    texts, exc = await feed(bot, upd(message=mk_photo(bump())), "photo mid-wizard")
    all_ok &= check("3a photo mid-wizard -> no crash, no reply",
                    exc is None and not texts, f"exc={exc!r} texts={texts!r}")

    # b) photo with no wizard -> must NOT crash
    await propr_bot.dp.storage.set_state(state_key, None)
    texts, exc = await feed(bot, upd(message=mk_photo(bump())), "photo no-wizard")
    all_ok &= check("3b photo no-wizard -> no crash", exc is None,
                    f"exc={exc!r} texts={texts!r}")

    # c) bare /cancel mid-wizard bypasses throttle -> wizard aborted
    await propr_bot.dp.storage.set_state(state_key, propr_bot.Wizard.asset.state)
    propr_bot.THROTTLE[USER_ID] = 1e18  # simulate <2s since last message
    texts, exc = await feed(bot, upd(message=mk_msg("/cancel", bump())), "/cancel mid-wizard")
    st = await propr_bot.dp.storage.get_state(state_key)
    all_ok &= check("3c /cancel mid-wizard -> aborted (throttle bypass)",
                    exc is None and any("Wizard cancelled" in t for t in texts) and st is None,
                    f"exc={exc!r} texts={texts!r} state={st!r}")

    # d) typing while in Wizard.mode -> re-prompt with buttons
    await propr_bot.dp.storage.set_state(state_key, propr_bot.Wizard.mode.state)
    texts, exc = await feed(bot, upd(message=mk_msg("hello", bump())), "text in mode step")
    all_ok &= check("3d text in Wizard.mode -> 'Tap a button' re-prompt",
                    exc is None and any("Tap a button" in t for t in texts),
                    f"exc={exc!r} texts={texts!r}")
    await propr_bot.dp.storage.set_state(state_key, None)

    # e) slash-less 'wizard' / 'cancel ETH' -> no crash (removed from router table)
    for plain in ("wizard", "cancel ETH"):
        texts, exc = await feed(bot, upd(message=mk_msg(plain, bump())), f"plain '{plain}'")
        all_ok &= check(f"3e plain '{plain}' -> no crash", exc is None,
                        f"exc={exc!r} texts={texts!r}")

    # ============ summary ============
    print("=" * 60)
    failed = [n for n, ok_ in RESULTS if not ok_]
    if failed:
        print(f"FAILED {len(failed)}/{len(RESULTS)}: {failed}")
    else:
        print(f"ALL {len(RESULTS)} CASES PASSED")
    print(f"(trigger persistence redirected to {_TMP})")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
