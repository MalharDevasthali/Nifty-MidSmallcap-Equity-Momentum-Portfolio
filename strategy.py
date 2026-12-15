"""Momentum rules: filters, ranking, the sell/buy plan, sizing, the withdrawal rule and the funds check.

Every number comes from config.yaml (cfg). Nothing here places orders or writes the ledger.
"""
import math
import pickle
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
CANDLE_DIR = BASE_DIR / "data" / "candles"
CANDLE_KEEP_DAYS = 5  # saved downloads older than this are deleted; only the current day's is ever reused
IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist():
    """Now in IST without the offset, the way the ledger stores times (the server's clock may be on UTC)."""
    return datetime.now(IST).replace(tzinfo=None)


def add_months(day, months):
    month_index = day.year * 12 + day.month - 1 + months
    year, month = divmod(month_index, 12)
    month += 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def month_end(day):
    return date(day.year, day.month, monthrange(day.year, day.month)[1])


def candle_window(asof, cfg):
    """(start, end) of the daily candles a scan on asof needs. End is the day before asof."""
    base_end = month_end(add_months(asof, -cfg["lookback_months"]))
    liquidity_start = add_months(asof, -cfg["liquidity_months"])
    start = min(base_end - timedelta(days=20), liquidity_start)
    return start, asof - timedelta(days=1)


def clean_candle_cache(log=print):
    """Delete saved candle downloads more than CANDLE_KEEP_DAYS days old. A deleted day is downloaded again
    if it's ever needed."""
    cutoff = datetime.now().timestamp() - CANDLE_KEEP_DAYS * 86400
    old = [f for f in CANDLE_DIR.glob("*.pkl") if f.stat().st_mtime < cutoff] if CANDLE_DIR.exists() else []
    for file in old:
        file.unlink(missing_ok=True)
    if old:
        log(f"Deleted {len(old)} saved candle file(s) older than {CANDLE_KEEP_DAYS} days.")


def load_candles(kite, symbols, asof, cfg, log=print, live=True):
    """Daily candles for every symbol, cached per scan day so a second scan (or the 15:00 run after the
    early prefetch) needs no historical calls. A past-date replay also loads asof itself, for its close."""
    CANDLE_DIR.mkdir(parents=True, exist_ok=True)
    clean_candle_cache(log)
    start, end = candle_window(asof, cfg)
    if not live:
        end = asof
    cache_file = CANDLE_DIR / f"{asof}_{start}_{end}.pkl"
    cache = {}
    if cache_file.exists():
        cache = pickle.loads(cache_file.read_bytes())
    instruments = kite.instruments()
    missing = [s for s in symbols if s not in cache and s in instruments]
    if missing:
        log(f"Downloading daily candles for {len(missing)} stocks ({start} to {end}). About "
            f"{math.ceil(len(missing) * 0.36 / 60)} min.")
    for count, symbol in enumerate(missing, 1):
        try:
            cache[symbol] = kite.daily_candles(symbol, start, end)
        except Exception as error:
            log(f"Candles for {symbol} failed ({error}). It will fail the filters this run.")
            continue
        if count % 50 == 0:
            log(f"  candles: {count}/{len(missing)}")
            cache_file.write_bytes(pickle.dumps(cache))
    if missing:
        cache_file.write_bytes(pickle.dumps(cache))
    return cache


def scan(kite, symbols, asof, cfg, log=print, live=True, graduates=()):
    """Rank the universe. live=True uses live prices (the month-end run); False uses asof's close (a replay).

    Returns one row per symbol: price, base close, return, average traded value, filter results and rank.
    Rank counts only stocks that pass every filter (1 = highest return). Symbols in graduates (held stocks that
    left the universe for graduate_index) are ranked alongside and marked row["graduate"] = True.
    """
    graduates = set(graduates)
    excluded = set(cfg["exclude_symbols"])
    symbols = [s for s in symbols if s not in excluded]
    candles = load_candles(kite, symbols, asof, cfg, log, live)
    base_end = pd.Timestamp(month_end(add_months(asof, -cfg["lookback_months"])))
    base_month_start = base_end.replace(day=1)
    liquidity_start = pd.Timestamp(add_months(asof, -cfg["liquidity_months"]))
    asof_ts = pd.Timestamp(asof)

    if live:
        instruments = kite.instruments()
        prices = kite.ltp([s for s in symbols if s in instruments])
    else:
        prices = {}
        for symbol, frame in candles.items():
            on_day = frame[frame.index == pd.Timestamp(asof)]
            if len(on_day):
                prices[symbol] = float(on_day["close"].iloc[-1])

    rows = []
    for symbol in symbols:
        frame = candles.get(symbol)
        price = prices.get(symbol)
        row = {"symbol": symbol, "price": price, "base_close": None, "ret": None, "adtv_cr": None,
               "price_ok": False, "liquidity_ok": False, "passed": False, "rank": None, "note": ""}
        if symbol in graduates:
            row["graduate"] = True
        if frame is None or frame.empty:
            row["note"] = "no candles"
            rows.append(row)
            continue
        base = frame[(frame.index >= base_month_start) & (frame.index <= base_end)]
        window = frame[(frame.index > liquidity_start) & (frame.index < asof_ts)]
        if not window.empty:
            row["adtv_cr"] = float((window["close"] * window["volume"]).mean() / 1e7)
        if base.empty:
            row["note"] = f"no close in {base_end:%b %Y}"
        else:
            row["base_close"] = float(base["close"].iloc[-1])
        if price is None:
            row["note"] = row["note"] or "no price"
        elif row["base_close"]:
            row["ret"] = price / row["base_close"] - 1
        row["price_ok"] = price is not None and price >= cfg["min_price"]
        row["liquidity_ok"] = row["adtv_cr"] is not None and row["adtv_cr"] >= cfg["min_avg_traded_value_cr"]
        row["passed"] = row["price_ok"] and row["liquidity_ok"] and row["ret"] is not None
        rows.append(row)

    passing = sorted((r for r in rows if r["passed"]), key=lambda r: r["ret"], reverse=True)
    for rank, row in enumerate(passing, 1):
        row["rank"] = rank
    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, -(r["ret"] or -9)))
    return rows


def graduate_note(cfg):
    return f"graduated to {cfg.get('graduate_index') or 'Nifty 100'}"


def failure_reason(row, cfg):
    if row is None:
        if cfg.get("keep_graduates"):
            return f"left the universe (not in {cfg.get('graduate_index') or 'Nifty 100'})"
        return "left the universe"
    if not row["price_ok"]:
        return f"price below ₹{cfg['min_price']}" if row["price"] is not None else row["note"] or "no price"
    if not row["liquidity_ok"]:
        return f"traded value below ₹{cfg['min_avg_traded_value_cr']} cr/day"
    if row["ret"] is None:
        return row["note"] or "no return"
    return None


def make_plan(scan_rows, positions, cash, held_prices, cfg, withdrawal_due):
    """The month's sells, buys and withdrawal.

    positions: momentum ledger holdings, symbol -> qty. held_prices: live price of each held symbol
    (needed for stocks that left the universe). cash: Kite free cash.
    """
    by_symbol = {row["symbol"]: row for row in scan_rows}
    holdings_value = sum(qty * held_prices[symbol] for symbol, qty in positions.items())
    aum = holdings_value + cash
    num_stocks = cfg["num_stocks"]
    target = aum / num_stocks

    sells, keep, graduates = [], [], []
    for symbol, qty in sorted(positions.items()):
        row = by_symbol.get(symbol)
        reason = failure_reason(row, cfg)
        if reason is None and row["rank"] > cfg["exit_rank"]:
            reason = f"rank {row['rank']} > {cfg['exit_rank']}"
        graduate = bool(row and row.get("graduate"))
        if graduate and reason:
            reason += f" ({graduate_note(cfg)})"
        price = held_prices[symbol]
        if reason:
            sells.append({"symbol": symbol, "qty": qty, "price": price, "amount": qty * price, "reason": reason,
                          "rank": row["rank"] if row else None})
        else:
            keep.append(symbol)
            if graduate:
                graduates.append(symbol)

    slots = max(0, num_stocks - len(keep))
    excluded = set(cfg["exclude_symbols"])
    buys = []
    for row in scan_rows:
        if len(buys) >= slots:
            break
        if not row["passed"] or row["symbol"] in positions or row["symbol"] in excluded or row.get("graduate"):
            continue  # a graduate is only ever kept, never bought fresh
        qty = math.floor(target / row["price"])
        if qty <= 0:
            continue
        buys.append({"symbol": row["symbol"], "qty": qty, "price": row["price"], "amount": qty * row["price"],
                     "rank": row["rank"], "reason": f"rank {row['rank']}"})

    proceeds = sum(s["amount"] for s in sells)
    buy_total = sum(b["amount"] for b in buys)
    withdrawal = round(aum * cfg["withdraw_pct"] / 100, 2) if withdrawal_due else 0.0
    trims = []
    if withdrawal:
        # Withdraw from sale money; if that's short, sell a thin equal slice of every kept holding.
        short = withdrawal - (cash + proceeds - buy_total)
        if short > 0 and keep:
            slice_value = short / len(keep)
            for symbol in keep:
                price = held_prices[symbol]
                qty = min(positions[symbol], math.ceil(slice_value / price))
                trims.append({"symbol": symbol, "qty": qty, "price": price, "amount": qty * price,
                              "reason": "withdrawal slice"})
    plan = {"aum": aum, "holdings_value": holdings_value, "cash": cash, "target": target, "sells": sells,
            "trims": trims, "buys": buys, "withdrawal": withdrawal, "kept": keep, "graduates": graduates}
    return totals(plan, cfg)


def totals(plan, cfg):
    """Amounts and totals. Charges are filled in separately from Kite's contract note (set_charges)."""
    for order in plan["sells"] + plan["trims"] + plan["buys"]:
        order["amount"] = order["qty"] * order["price"]
        order.setdefault("charges", None)
    plan["proceeds"] = sum(o["amount"] for o in plan["sells"] + plan["trims"])
    plan["buy_total"] = sum(b["amount"] for b in plan["buys"])
    known = [o["charges"] for o in plan["sells"] + plan["trims"] + plan["buys"] if o["charges"] is not None]
    plan["charges"] = sum(known) if known else None
    return plan


def set_charges(plan, sell_charges, buy_charges, cfg):
    """Put each order's charges (from Kite's contract note, None if unavailable) into the plan."""
    for order, charges in zip(plan["sells"] + plan["trims"], sell_charges):
        order["charges"] = charges
    for order, charges in zip(plan["buys"], buy_charges):
        order["charges"] = charges
    return totals(plan, cfg)


def scale_buys(plan, factor, cfg):
    """'Buy smaller': shrink every buy by the same factor."""
    for buy in plan["buys"]:
        buy["qty"] = math.floor(plan["target"] * factor / buy["price"])
        buy["charges"] = None  # the quantity changed; the caller re-prices charges
    plan["buys"] = [b for b in plan["buys"] if b["qty"] > 0]
    return totals(plan, cfg)


def topup_buys(amount, positions, prices):
    """Top up: split amount equally across the held stocks, in whole shares. What rounding leaves goes one share
    at a time to whichever affordable stock has received the least so far. Returns (buys, left over)."""
    symbols = sorted(s for s in positions if prices.get(s))
    if not symbols or amount <= 0:
        return [], amount
    per_stock = amount / len(symbols)
    qty = {s: math.floor(per_stock / prices[s]) for s in symbols}
    left = amount - sum(qty[s] * prices[s] for s in symbols)
    while True:
        affordable = [s for s in symbols if prices[s] <= left]
        if not affordable:
            break
        pick = min(affordable, key=lambda s: (qty[s] * prices[s], s))
        qty[pick] += 1
        left -= prices[pick]
    buys = [{"symbol": s, "qty": qty[s], "price": prices[s], "amount": qty[s] * prices[s], "reason": "top-up",
             "charges": None} for s in symbols if qty[s]]
    return buys, round(left, 2)


def funds_check(plan):
    """Shortfall in ₹ (0 when there's enough): buys + withdrawal must fit in Kite free cash + sale proceeds
    (sale credit is usable the same day). Charges are for reporting only."""
    return max(0.0, round(plan["buy_total"] + plan["withdrawal"] - plan["proceeds"] - plan["cash"], 2))


def deployment_summary(plan, num_stocks):
    deployed = plan["buy_total"]
    fresh = max(0.0, deployed + plan["withdrawal"] - plan["proceeds"] - plan["cash"])
    leftover = plan.get("leftover", 0.0)
    return {
        # New money the buys need beyond sale money and leftover cash, whatever you've set so far.
        "min_new_money": max(0.0, deployed + plan["withdrawal"] - plan["proceeds"] - leftover),
        "stocks_bought": len(plan["buys"]),
        "per_stock": plan["aum"] / num_stocks,
        "deployed": deployed,
        "deployed_pct": deployed / plan["aum"] * 100 if plan["aum"] else 0,
        "proceeds_used": min(plan["proceeds"], deployed),
        "fresh_cash_needed": fresh,
        "idle_after": plan["cash"] + plan["proceeds"] + fresh - deployed - plan["withdrawal"] - (plan.get("charges") or 0),
    }


# ---- performance (time-weighted, so deposits and withdrawals don't count as return) ----

def _period_returns(ledger, current_aum, now_ts):
    """[(asof, return)] for each month between live runs, ending with now. Charges come out of leftover cash,
    so AUM is already after charges and each month's return is after that month's charges."""
    snaps = ledger.snapshots()
    periods = []
    for previous, current in zip(snaps, snaps[1:]):
        base = previous["aum_post"] + ledger.deposits_between(previous["recorded_ts"], current["ts"])
        periods.append((current["asof"], current["aum_pre"] / base - 1 if base else 0))
    if snaps and current_aum is not None:
        base = snaps[-1]["aum_post"] + ledger.deposits_between(snaps[-1]["recorded_ts"], now_ts)
        periods.append(("now", current_aum / base - 1 if base else 0))
    return snaps, periods


def twelve_month_return(ledger, asof, current_aum):
    """Time-weighted return over the 12 months to asof, or None with less than 12 months of history."""
    now_ts = _now_ist().isoformat(timespec="microseconds")
    snaps, periods = _period_returns(ledger, current_aum, now_ts)
    year_ago = add_months(asof, -12)
    start = [i for i, s in enumerate(snaps) if date.fromisoformat(s["asof"]) <= month_end(year_ago)]
    if not start:
        return None
    growth = 1.0
    for _, ret in periods[start[-1]:]:
        growth *= 1 + ret
    return growth - 1


def cagr(ledger, current_aum):
    """Annualised time-weighted return since the first live run, after charges."""
    now_ts = _now_ist().isoformat(timespec="microseconds")
    snaps, periods = _period_returns(ledger, current_aum, now_ts)
    if not snaps:
        return None
    days = (_now_ist().date() - date.fromisoformat(snaps[0]["asof"])).days
    growth = 1.0
    for _, ret in periods:
        growth *= 1 + ret
    if days < 30:
        return None
    return growth ** (365 / days) - 1


def xirr(flows):
    """The yearly rate r at which sum(amount / (1+r)^(days/365)) = 0, for [(date, amount)] with money you put in
    negative and money you have or took out positive. None if it can't be solved."""
    if not flows or not any(a < 0 for _, a in flows) or not any(a > 0 for _, a in flows):
        return None
    start = min(d for d, _ in flows)

    def npv(rate):
        return sum(a / (1 + rate) ** ((d - start).days / 365) for d, a in flows)

    low, high = -0.9999, 100.0
    if npv(low) * npv(high) > 0:
        return None
    for _ in range(200):  # bisection: slow but always lands
        mid = (low + high) / 2
        if npv(low) * npv(mid) <= 0:
            high = mid
        else:
            low = mid
    return (low + high) / 2


def investor_xirr(ledger, current_aum, today):
    """XIRR of your own money: every funds added (top-ups, rebalance new money, stocks added) goes in on its
    date; withdrawals come out; today's value (stocks + leftover cash, which is after charges) is what you have.
    None until 30 days after the first money went in."""
    flows = []
    for entry in ledger.journal():
        day = date.fromisoformat(entry["date"])
        if entry["kind"] == "deposit":
            flows.append((day, -entry["amount"]))
        elif entry["kind"] == "withdrawal":
            flows.append((day, -entry["amount"]))  # stored negative: money back to you
    if not flows or current_aum is None or (today - min(d for d, _ in flows)).days < 30:
        return None
    return xirr(flows + [(today, current_aum)])


def withdrawal_due(ledger, asof, current_aum, cfg):
    if ledger.withdrawn_in_year(asof.year):
        return False, None
    ret = twelve_month_return(ledger, asof, current_aum)
    return ret is not None and ret * 100 >= cfg["withdraw_trigger_pct"], ret
