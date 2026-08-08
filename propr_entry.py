"""
Propr entry bot - one-shot position opener with risk-based sizing.
Shared core (open_position) is imported by propr_bot.py (Telegram).

Usage:
  python propr_entry.py --asset BTC --side long --entry 95000 --risk 1 --sl 90000 --tp 100000
  python propr_entry.py --asset ETH --side long --risk 0.5 --sl 3300 --tp 2900   # market entry, price from Hyperliquid feed
  python propr_entry.py --asset BTC --side long --entry 95000 --sl 90000 --tp 100000 --qty 0.001   # manual qty, no risk math
  python propr_entry.py ... --dry          # print request JSON, send nothing
  python propr_entry.py ... --beta         # use api.beta.propr.xyz

API key: PROPR_API_KEY env var or .env file in cwd.
Account: auto-detected from active challenge attempt (first one).
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal, ROUND_DOWN

# --- ULID (Crockford base32, 26 chars) - required by intentId/orderGroupId ---
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid() -> str:
    n = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    s = ""
    for _ in range(26):
        s = _ALPHABET[n & 31] + s
        n >>= 5
    return s


# --- HTTP ---
def api(base_url, path, api_key=None, payload=None, method=None):
    m = method or ("POST" if payload is not None else "GET")
    req = urllib.request.Request(base_url + path, method=m)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "propr-sdk/0.1.0")  # WAF 403s default urllib UA
    if api_key:
        req.add_header("X-API-Key", api_key)
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        with urllib.request.urlopen(req, data=body, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode())
        except Exception:
            err = {}
        return e.code, err


def load_env():
    for path in (".env", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
        if os.path.exists(path):
            for line in open(path, encoding="utf-8"):
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
            return


# --- min qty steps (docs table) ---
MIN_QTY = {"BTC": "0.001", "ETH": "0.01", "SOL": "0.1", "DOGE": "1",
           "XRP": "1", "AVAX": "0.1", "LINK": "0.1"}


def round_down_qty(qty: Decimal, asset: str) -> Decimal:
    step = Decimal(MIN_QTY.get(asset, "0.01"))
    q = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step
    if q < step:
        raise ValueError(f"computed qty {qty} < min qty {step} for {asset} - risk too small or SL too far")
    return q


def fetch_mid(asset: str) -> Decimal:
    """Current mid price from Hyperliquid public feed (no auth).
    allMids covers native perps; HIP-3/pre-IPO (SPCX, AAPL...) live in l2Book
    and need the 'xyz:' coin prefix."""
    sym = asset.split(":")[-1]
    code, data = api("https://api.hyperliquid.xyz", "/info", payload={"type": "allMids"})
    if code == 200 and sym in data:
        return Decimal(str(data[sym]))
    for attempt in range(3):  # l2Book can transiently return null - retry
        for coin in (sym, "xyz:" + sym):
            code, book = api("https://api.hyperliquid.xyz", "/info",
                             payload={"type": "l2Book", "coin": coin})
            if code == 200 and isinstance(book, dict):
                levels = book.get("levels", [[], []])
                bid = levels[0][0]["px"] if levels[0] else None
                ask = levels[1][0]["px"] if levels[1] else None
                if bid is not None and ask is not None:
                    return (Decimal(str(bid)) + Decimal(str(ask))) / 2
        time.sleep(0.5)
    raise RuntimeError(f"{asset} not found on Hyperliquid")


def norm_asset(s: str) -> str:
    """Uppercase symbol but keep the HIP-3 'xyz:' prefix lowercase."""
    s = s.strip().upper()
    return "xyz:" + s[4:] if s.startswith("XYZ:") else s


def sym_of(asset: str) -> str:
    """Symbol without the HIP-3 prefix - use for all comparisons."""
    return asset.split(":")[-1]


def canonical_asset(asset: str) -> str:
    """Native perps stay plain; HIP-3/pre-IPO (not in allMids) get the 'xyz:'
    prefix that orders require (13450 EXCHANGE_ASSET_NOT_FOUND otherwise)."""
    a = norm_asset(asset)
    if a.lower().startswith("xyz:"):
        return a
    code, data = api("https://api.hyperliquid.xyz", "/info", payload={"type": "allMids"})
    if code == 200 and a in data:
        return a
    return "xyz:" + a


# --- margin: auto-enforce isolated + max leverage per asset ---
_LEV_CACHE: dict = {}


def get_max_leverage(asset: str) -> int:
    """Best-known max leverage: overrides first (plain or xyz: form), else ladder estimate."""
    if not _LEV_CACHE:
        code, d = api("https://api.propr.xyz/v1", "/leverage-limits/effective")
        if code == 200:
            _LEV_CACHE.update(d)
    ov = _LEV_CACHE.get("overrides", {})
    sym = asset.split(":")[-1]
    for form in (asset, "xyz:" + sym):
        if form in ov:
            return int(ov[form])
    return 4 if asset.lower().startswith("xyz:") else 2


def ensure_margin(asset: str, account_id: str, api_key: str,
                  base_url: str = "https://api.propr.xyz/v1") -> tuple[str, int]:
    """Set margin config to isolated + highest leverage the server accepts.
    Tries candidates high→low (overrides, then 4x/2x/1x) and both asset forms
    (plain and xyz: prefix — HIP-3 PUTs require the prefixed form).
    Returns (note, applied_leverage)."""
    get_max_leverage(asset)  # populate _LEV_CACHE (overrides) first
    sym = asset.split(":")[-1]
    xyz_form = "xyz:" + sym
    forms = [asset] + ([xyz_form] if xyz_form != asset else [])

    code, cfg = api(base_url, f"/accounts/{account_id}/margin-config/{asset}",
                    api_key=api_key)
    cur = None
    if code == 200:
        cur = (cfg.get("marginMode"), int(cfg.get("leverage", 0)), cfg.get("configId"))

    ov = _LEV_CACHE.get("overrides", {})
    cands = [int(ov[f]) for f in forms if f in ov] or [4, 2, 1]

    applied = None
    for lev in cands:
        if cur and cur[0] == "isolated" and cur[1] == lev:
            applied = lev
            break
        cfg_id = cur[2] if cur else f"urn:prp-margin-config:auto-{sym}"
        for form in forms:
            code2, res = api(base_url,
                             f"/accounts/{account_id}/margin-config/{cfg_id}",
                             api_key=api_key, method="PUT",
                             payload={"exchange": "hyperliquid", "asset": form,
                                      "marginMode": "isolated", "leverage": lev})
            if code2 in (200, 201):
                applied = lev
                break
        if applied:
            break
    if applied is None:
        raise RuntimeError(f"margin config failed for {asset}: server rejected all candidates")

    if cur and cur[0] == "isolated" and cur[1] == applied:
        return f"margin ok: {asset} isolated {applied}x (unchanged)", applied
    was = f"{cur[0]} {cur[1]}x" if cur else "none"
    return f"margin set: {asset} -> isolated {applied}x (was {was})", applied


def get_account_id(base_url: str, api_key: str) -> str:
    code, acc = api(base_url, "/challenge-attempts?status=active", api_key=api_key)
    if code != 200 or not acc.get("data"):
        raise RuntimeError(f"no active challenge attempt ({code} {acc})")
    return acc["data"][0]["accountId"]


def open_position(asset: str, side: str, sl: str, tp: str, tp2: str | None = None,
                  risk: float | None = None, qty: str | None = None,
                  entry: str | None = None, equity_override: float | None = None,
                  dry: bool = False, beta: bool = False, api_key: str | None = None,
                  enforce_margin: bool = True) -> dict:
    """One-shot bracket: market/limit entry + stop_market SL + take_profit TP(s).
    Returns dict with sizing info, payload, and API result (or errors)."""
    load_env()
    base_url = "https://api.beta.propr.xyz/v1" if beta else "https://api.propr.xyz/v1"
    api_key = api_key or os.environ.get("PROPR_API_KEY", "")
    if not api_key and not dry:
        raise RuntimeError("PROPR_API_KEY not set (or pass --equity for dry runs)")

    asset = canonical_asset(asset)  # HIP-3 -> 'xyz:' prefix (orders require it)

    entry_d = Decimal(entry) if entry else None
    sl_d, tp_d = Decimal(sl), Decimal(tp)
    tp2_d = Decimal(tp2) if tp2 else None
    ref = entry_d if entry_d else fetch_mid(asset)

    if side == "long":
        if not (sl_d < ref < tp_d):
            raise ValueError(f"long needs sl < ref < tp (ref={ref})")
        if tp2_d is not None and not (tp_d < tp2_d):
            raise ValueError(f"long needs tp1 < tp2 ({tp_d} < {tp2_d})")
    elif side == "short":
        if not (sl_d > ref > tp_d):
            raise ValueError(f"short needs sl > ref > tp (ref={ref})")
        if tp2_d is not None and not (tp_d > tp2_d):
            raise ValueError(f"short needs tp1 > tp2 ({tp_d} > {tp2_d})")
    else:
        raise ValueError(f"side must be long|short, got {side}")

    # --- sizing ---
    if qty:
        qty_d = Decimal(qty)
    else:
        if not risk:
            raise ValueError("need risk or qty")
        if equity_override:
            equity = Decimal(str(equity_override))
        else:
            account_id = get_account_id(base_url, api_key)
            code, a = api(base_url, f"/accounts/{account_id}", api_key=api_key)
            if code != 200:
                raise RuntimeError(f"get_account failed ({code} {a})")
            equity = (Decimal(str(a.get("balance", 0)))
                      + Decimal(str(a.get("totalUnrealizedPnl", 0)))
                      + Decimal(str(a.get("isolatedPositionMargin", 0))))
        risk_amt = equity * Decimal(str(risk)) / 100
        dist = (ref - sl_d) if side == "long" else (sl_d - ref)
        if dist <= 0:
            raise ValueError("SL distance must be positive")
        qty_d = round_down_qty(risk_amt / dist, asset)

    # --- build batch ---
    buy = side == "long"
    entry_type = "limit" if entry_d else "market"
    orders = [{
        "intentId": ulid(),
        "exchange": "hyperliquid", "type": entry_type,
        "side": "buy" if buy else "sell", "positionSide": side,
        "productType": "perp", "timeInForce": "GTC" if entry_d else "IOC",
        "asset": asset, "base": asset, "quote": "USDC",
        "quantity": str(qty_d), "reduceOnly": False, "closePosition": False,
    }]
    if entry_d:
        orders[0]["price"] = str(entry_d)
    # SL covers the full position; TP legs split it (laddered TP1/TP2)
    tp_legs = [("take_profit_market", tp_d, qty_d)]
    if tp2_d is not None:
        tp_qty1 = round_down_qty(qty_d / 2, asset)
        tp_legs = [("take_profit_market", tp_d, tp_qty1),
                   ("take_profit_market", tp2_d, qty_d - tp_qty1)]
    for otype, trig, oqty in [("stop_market", sl_d, qty_d)] + tp_legs:
        orders.append({
            "intentId": ulid(),
            "exchange": "hyperliquid", "type": otype,
            "side": "buy" if buy else "sell",  # must ALIGN with positionSide (13096)
            "positionSide": side,
            "productType": "perp", "timeInForce": "GTC",
            "asset": asset, "base": asset, "quote": "USDC",
            "quantity": str(oqty), "triggerPrice": str(trig),
            "reduceOnly": True, "closePosition": False,
        })
    payload = {"orderGroupId": ulid(), "orders": orders}

    result = None
    account_id = None
    margin_note = None
    applied_lev = None
    if not dry:
        account_id = get_account_id(base_url, api_key)
        if enforce_margin:
            margin_note, applied_lev = ensure_margin(asset, account_id, api_key, base_url)

    # safety: SL must trigger before liquidation at the enforced leverage
    if enforce_margin:
        lev = applied_lev or get_max_leverage(asset)
        dist_frac = abs(ref - sl_d) / ref
        if dist_frac > 0.9 / lev:
            raise ValueError(
                f"SL distance {dist_frac:.1%} too wide for {lev}x leverage "
                f"(liquidation ~{100 / lev:.0f}% away) — liquidation would hit before SL. "
                f"Tighten SL or lower leverage.")

    if not dry:
        code, res = api(base_url, f"/accounts/{account_id}/orders", api_key=api_key, payload=payload)
        if code == 404 and res.get("code") == 13450 and asset.lower().startswith("xyz:"):
            # HIP-3: retry with plain base (asset must stay prefixed)
            sym = asset.split(":")[-1]
            for o in payload["orders"]:
                o["base"] = sym
            code, res = api(base_url, f"/accounts/{account_id}/orders",
                            api_key=api_key, payload=payload)
        if code not in (200, 201):
            raise RuntimeError(f"{code} {json.dumps(res)}")
        result = res.get("data", [])

    out = {"ref": ref, "qty": qty_d, "payload": payload, "result": result,
           "account_id": account_id, "margin_note": margin_note,
           "applied_lev": applied_lev, "dry": dry, "base_url": base_url}
    if risk is not None:
        out["equity"] = equity
        out["risk_amt"] = risk_amt
    return out


def watch_and_open(asset: str, side: str, trigger: str, trigger_dir: str,
                   sl: str, tp: str, tp2: str | None = None,
                   risk: float | None = None, qty: str | None = None,
                   poll_secs: float = 10.0, on_fire=None, dry: bool = False) -> dict:
    """Client-side trigger entry: poll Hyperliquid mid until it crosses the
    level (below = mid <= trigger, above = mid >= trigger), then fire the
    bracket (market entry + SL/TP). on_fire(str) called before firing."""
    trig = Decimal(trigger)
    while True:
        mid = fetch_mid(asset)
        crossed = (mid <= trig) if trigger_dir == "below" else (mid >= trig)
        if crossed:
            break
        time.sleep(poll_secs)
    if on_fire:
        on_fire(f"trigger crossed: {asset} mid={mid} target={trig} ({trigger_dir})")
    return open_position(asset, side, sl, tp, tp2, risk, qty,
                         None, None, dry=dry)


def main():
    p = argparse.ArgumentParser(description="Propr one-shot entry with SL/TP")
    p.add_argument("--asset", required=True)
    p.add_argument("--side", required=True, choices=["long", "short"])
    p.add_argument("--entry", help="entry price (limit order); omit = market entry sized from live mid")
    p.add_argument("--trigger", help="trigger price: watch market, fire bracket when price crosses it")
    p.add_argument("--trigger-dir", choices=["above", "below"], default="below",
                   help="trigger direction: below = mid <= trigger (default), above = mid >= trigger")
    p.add_argument("--sl", required=True, help="stop loss price")
    p.add_argument("--tp", required=True, help="take profit price")
    p.add_argument("--tp2", help="second take profit (position splits 50/50 between TPs)")
    p.add_argument("--risk", type=float, help="risk %% of equity to lose if SL hits")
    p.add_argument("--qty", help="manual quantity (overrides risk sizing)")
    p.add_argument("--equity", type=float, help="override account equity (for dry runs)")
    p.add_argument("--dry", action="store_true", help="print request, send nothing")
    p.add_argument("--beta", action="store_true", help="use beta environment")
    p.add_argument("--no-margin", action="store_true",
                   help="skip auto-enforcing isolated + max leverage")
    args = p.parse_args()

    if not args.qty and not args.risk:
        p.error("need --risk or --qty")
    if args.qty and args.risk:
        p.error("use only one of --risk / --qty")

    try:
        if args.trigger:
            o = watch_and_open(args.asset, args.side, args.trigger, args.trigger_dir,
                               args.sl, args.tp, args.tp2, args.risk, args.qty,
                               on_fire=lambda msg: print(f"[TRIGGER] {msg}"),
                               dry=args.dry)
        else:
            o = open_position(args.asset, args.side, args.sl, args.tp, args.tp2,
                              args.risk, args.qty, args.entry, args.equity,
                              args.dry, args.beta, enforce_margin=not args.no_margin)
    except (RuntimeError, ValueError) as e:
        sys.exit(f"ERROR: {e}")

    if o.get("margin_note"):
        print(o["margin_note"])

    if "equity" in o:
        print(f"SIZING  equity={o['equity']} risk%={args.risk} risk_amt={o['risk_amt']} "
              f"ref_price={o['ref']} qty={o['qty']} notional={o['qty'] * o['ref']}")
    else:
        print(f"SIZING  ref_price={o['ref']} qty={o['qty']} notional={o['qty'] * o['ref']}")
    print(json.dumps(o["payload"], indent=2))
    if o["dry"]:
        print("\n[DRY RUN - nothing sent]")
        return
    print("\nRESULT:")
    for ord_ in o["result"]:
        print(f"  {ord_['type']:22s} {ord_['side']:4s} qty={ord_['quantity']:>10s} "
              f"trig={ord_.get('triggerPrice') or '-':>12s} -> {ord_['status']}  {ord_['orderId']}")


if __name__ == "__main__":
    main()
