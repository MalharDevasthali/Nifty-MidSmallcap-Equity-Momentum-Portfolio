"""Momentum bot: web app plus the month-end scheduler, in one process. Run python app.py.

On the AWS server systemd keeps it running. It listens on 127.0.0.1:8001 only (.env: WEB_HOST, WEB_PORT) and
`tailscale serve --https=8443` publishes it at https://<your-server>.ts.net:8443 (PAGE_URL in
.env). Kite login happens on the separate Kite login page (LOGIN_PAGE_URL), which writes the shared daily token
file (KITE_TOKEN_FILE). The scheduler only fires while this process runs, so it must be up (and Kite logged
in) at scan_time on the last trading day of the month.

Settings: config.yaml holds the defaults (in Git); changes made on the page go to data/settings.yaml (not in
Git) and are loaded on top of them.
"""
import json
import os
import sys
import threading
import webbrowser
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path

import uvicorn
import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse

import executor
import strategy
import universe
import login
from kite_client import IST, KiteClient, now_ist
from ledger import Ledger

LTP_CACHE_SECONDS = 15

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.yaml"  # defaults, in Git
SETTINGS_FILE = BASE_DIR / "data" / "settings.yaml"  # your changes from the Settings panel, not in Git
LAST_SCAN_FILE = BASE_DIR / "data" / "last_scan.json"
STATIC_DIR = BASE_DIR / "static"
LOG_DIR = BASE_DIR / "logs"

# key -> (type, meaning). Drives validation and the Settings panel.
# Auto mode (orders placed without asking) is turned off: too risky for now. The auto code paths below stay but
# can't be reached; to bring it back, set this to True and add "auto" to the page's mode button and Settings.
AUTO_MODE_ENABLED = False
MODES = ("paper", "confirm", "auto") if AUTO_MODE_ENABLED else ("paper", "confirm")

FIELDS = {
    "universe_index": (str, "Index whose constituents are scanned"),
    "keep_graduates": (bool, "Keep a holding that left the universe for graduate_index: ranked monthly, sold only "
                             "on rank or filters, never bought fresh (true/false)"),
    "graduate_index": (str, "Index a holding may graduate into (used when keep_graduates is true)"),
    "num_stocks": (int, "Stocks held"),
    "lookback_months": (int, "Return period used for ranking (months)"),
    "exit_rank": (int, "Sell when rank is worse than this"),
    "min_price": (float, "₹, minimum live price"),
    "min_avg_traded_value_cr": (float, "₹ crore a day, over liquidity_months"),
    "liquidity_months": (int, "Window for the traded-value filter (months)"),
    "scan_time": (str, "IST, last trading day of the month (HH:MM)"),
    "order_deadline": (str, "IST, no new orders after this (HH:MM)"),
    "order_type": (str, "CNC market orders, sells first then buys (MARKET only)"),
    "dp_charge_per_sell": (float, "₹ DP charge per stock sold, used only if zerodha.com/charges can't be read"),
    "withdraw_trigger_pct": (float, "% 12-month return needed to withdraw"),
    "withdraw_pct": (float, "% of AUM withdrawn, once a year"),
    "exclude_symbols": (list, "Never touched, plus every ETF (comma separated)"),
    "mode": (str, "paper (nothing placed) or confirm (orders only after you confirm). Auto is turned off."),
    "kite_cash_to_use": (float, "₹ of Kite free cash the next run may use; resets to 0 after a live run"),
    "prefetch_time": (str, "IST, month-end morning: download candles before the month-end scan (HH:MM)"),
    "holidays": (list, "Extra NSE holidays YYYY-MM-DD (NSE's own list is downloaded)"),
    "kite_env_file": (str, "Kite API key/secret file (this folder's .env)"),
    "kite_token_file": (str, "Daily access token, shared with the Kite login page so one login serves every app "
                             "(KITE_TOKEN_FILE in .env overrides this; read at start-up)"),
}


# ---- config ----

def _hhmm(value):
    hour, minute = map(int, value.split(":"))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError
    return f"{hour:02d}:{minute:02d}"


def validate_config(raw):
    cfg, errors = {}, []
    for key, (kind, _) in FIELDS.items():
        value = raw.get(key)
        try:
            if kind is list:
                if isinstance(value, str):
                    value = [v.strip() for v in value.split(",") if v.strip()]
                value = [str(v).strip().upper() if key == "exclude_symbols" else str(v).strip() for v in value or []]
            elif kind is bool:
                if isinstance(value, str):
                    value = {"true": True, "yes": True, "on": True, "false": False, "no": False,
                             "off": False}.get(value.strip().lower())
                if not isinstance(value, bool):
                    raise ValueError
            elif kind is int:
                value = int(value)
                if value <= 0:
                    raise ValueError
            elif kind is float:
                value = float(value)
                if value < 0:
                    raise ValueError
            else:
                value = str(value).strip()
                if not value:
                    raise ValueError
        except (TypeError, ValueError):
            errors.append(f"{key}: invalid value {value!r}")
            continue
        cfg[key] = value
    for key in ("scan_time", "order_deadline", "prefetch_time"):
        try:
            cfg[key] = _hhmm(cfg[key])
        except (KeyError, ValueError):
            errors.append(f"{key}: use HH:MM")
    try:
        for day in cfg.get("holidays", []):
            date.fromisoformat(day)
    except ValueError:
        errors.append("holidays: use YYYY-MM-DD")
    if cfg.get("mode") not in MODES:
        errors.append(f"mode: choose {' or '.join(MODES)}")
    if cfg.get("order_type") != "MARKET":
        errors.append("order_type: only MARKET is supported")
    if not errors and cfg["exit_rank"] < cfg["num_stocks"]:
        errors.append("exit_rank must be at least num_stocks")
    return cfg, errors


def _read_yaml(path):
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}


def default_config():
    return _read_yaml(CONFIG_FILE)


def load_config():
    """config.yaml's defaults with your saved changes (data/settings.yaml) on top."""
    merged = {**default_config(), **_read_yaml(SETTINGS_FILE)}
    if merged.get("mode") not in MODES:
        merged["mode"] = "confirm"  # e.g. "auto" saved before auto mode was turned off
    cfg, errors = validate_config(merged)
    if errors:
        raise RuntimeError("config.yaml + data/settings.yaml: " + "; ".join(errors))
    return cfg


def save_config(cfg):
    """Save only what differs from config.yaml, to data/settings.yaml. config.yaml (in Git) is never written,
    so a git pull never conflicts, and a default changed in Git applies unless you've changed that setting."""
    defaults, _ = validate_config(default_config())
    changed = {k: v for k, v in cfg.items() if k in FIELDS and defaults.get(k) != v}
    SETTINGS_FILE.parent.mkdir(exist_ok=True)
    temporary = SETTINGS_FILE.with_suffix(".tmp")
    temporary.write_text("# Your changes from the Settings panel, on top of config.yaml. Not in Git.\n"
                         + (yaml.safe_dump(changed, sort_keys=False, allow_unicode=True) if changed else ""),
                         encoding="utf-8")
    os.replace(temporary, SETTINGS_FILE)


# ---- log the page can show ----

log_lines = deque(maxlen=400)


def log(message):
    stamp = now_ist()
    line = f"{stamp:%d %b %H:%M:%S}  {message}"
    log_lines.append(line)
    print(line, flush=True)
    LOG_DIR.mkdir(exist_ok=True)
    with open(LOG_DIR / f"run_{stamp:%Y-%m}.log", "a", encoding="utf-8") as file:
        file.write(line + "\n")


LOG_KEEP_DAYS = 90


def delete_old_logs():
    """Delete files in logs/ not written to for LOG_KEEP_DAYS days. Runs at start-up and once a day.
    Only logs/ is touched (the ledger lives in data/), and today's api.log is left to its own handler."""
    cutoff = datetime.now().timestamp() - LOG_KEEP_DAYS * 86400
    removed = 0
    for path in LOG_DIR.glob("*"):
        if path.is_file() and path.name != "api.log" and path.stat().st_mtime < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError as error:
                log(f"Couldn't delete old log {path.name}: {error}")
    if removed:
        log(f"Deleted {removed} log file(s) older than {LOG_KEEP_DAYS} days.")


# ---- shared state ----

CONFIG = load_config()
ENV_FILE = BASE_DIR / CONFIG["kite_env_file"]


def env(key, default):
    return login.env_value(ENV_FILE, key, default)


HOST = env("WEB_HOST", "127.0.0.1")
PORT = int(env("WEB_PORT", "8001"))  # the Kite login page uses 8000
PAGE_URL = env("PAGE_URL", "http://127.0.0.1:8001")
# Kite's one redirect URL points at the Kite login page, so the login starts there too.
LOGIN_PAGE_URL = env("LOGIN_PAGE_URL", "http://127.0.0.1:8000/kite/login")
TOKEN_FILE = env("KITE_TOKEN_FILE", CONFIG["kite_token_file"])

kite = KiteClient(CONFIG["kite_env_file"], TOKEN_FILE)
ledger = Ledger()
missed_scan = {"message": None}  # set at start-up when today's month-end scan time passed while the app was down
run = {"stage": "idle"}
run_lock = threading.Lock()
exit_orders = []  # Exit now sells and top-up buys still running: one list of orders each
topup = {"plan": None, "running": False}  # the Top up preview waiting for Confirm; whether its buys are running
TOPUP_PREVIEW_SECONDS = 600
REINVEST_MIN = 40000.0  # Reinvest leftover is offered from this much leftover cash (about ₹2,000 a stock)
_ltp_cache = {"at": 0.0, "prices": {}}
_cash_cache = {"at": 0.0, "value": None}
_kite_cache = {"at": 0.0, "holdings": {}, "orders": []}
_pending_cache = {"at": 0.0}
_prev_close_cache = {"day": None, "closes": {}}
_prev_close_lock = threading.Lock()  # page polls overlap; fetch yesterday's closes once, not once per poll
PENDING_RETRY_SECONDS = 600
_holiday_cache = {"day": None, "set": set()}
BUSY = ("scanning", "executing")
last_scan = json.loads(LAST_SCAN_FILE.read_text()) if LAST_SCAN_FILE.exists() else {}


def holiday_set():
    today = now_ist().date()
    if _holiday_cache["day"] != today:
        _holiday_cache["set"] = universe.holidays(CONFIG["holidays"], log)
        _holiday_cache["day"] = today
    return _holiday_cache["set"]


def kite_snapshot():
    """Kite's holdings and today's bot orders, re-read at most every LTP_CACHE_SECONDS. Kite is the reference:
    the page's prices come from here, and the ledger is checked against it."""
    if not kite.logged_in():
        return None
    if datetime.now().timestamp() - _kite_cache["at"] >= LTP_CACHE_SECONDS:
        try:
            _kite_cache.update(holdings=kite.holdings_detail(), orders=kite.bot_orders_today(),
                               at=datetime.now().timestamp())
        except Exception as error:
            log(f"Couldn't read Kite holdings/orders: {error}")
    return _kite_cache if _kite_cache["at"] else None


def cached_ltp(symbols):
    """Prices for the Portfolio and P&L tabs, matching the Kite app: Kite's holdings price (live, or the
    official close after 15:30), with the last traded price for anything Kite doesn't list as a holding."""
    symbols = sorted(set(symbols))
    snapshot = kite_snapshot()
    if not symbols or snapshot is None:
        return {}
    prices = {s: h["price"] for s, h in snapshot["holdings"].items() if h["price"]}
    missing = [s for s in symbols if s not in prices]
    if missing:
        fresh = datetime.now().timestamp() - _ltp_cache["at"] < LTP_CACHE_SECONDS
        if not fresh or not set(missing) <= set(_ltp_cache["prices"]):
            try:
                _ltp_cache.update(prices=kite.ltp(missing), at=datetime.now().timestamp())
            except Exception as error:
                log(f"Live prices failed: {error}")
        prices.update({s: p for s, p in _ltp_cache["prices"].items() if s in missing})
    return prices


def holding_check(symbol, position, snapshot):
    """How a ledger position compares with Kite's holdings: (ok, text). Extra shares bought outside the bot
    are fine; fewer shares, a missing holding or a different average price are not."""
    if snapshot is None:
        return None, "Kite not checked (log in)"
    k = snapshot["holdings"].get(symbol)
    if not k or not k["qty"]:
        return False, "not in Kite holdings"
    if k["qty"] < position["qty"]:
        return False, f"Kite holds only {k['qty']}"
    if k["qty"] > position["qty"]:
        return True, f"Kite holds {k['qty']} ({k['qty'] - position['qty']} outside the bot)"
    if abs(k["avg_price"] - position["avg_price"]) > 0.01:
        return False, f"Kite average ₹{k['avg_price']:,.2f}"
    return True, "✓"


def orders_check(history, snapshot):
    """Today's bot orders in Kite vs what the ledger recorded: one row per Kite order, plus any recorded
    order Kite doesn't have."""
    if snapshot is None:
        return None
    recorded = {o.get("order_id"): o for o in history if o.get("order_id")}
    rows = []
    for k in snapshot["orders"]:
        mine = recorded.pop(k["order_id"], None)
        if mine is None:
            problem = "placed in Kite but not recorded in the ledger"
        elif k["status"] != mine.get("status") or k["filled"] != mine.get("filled") \
                or abs((k["average_price"] or 0) - (mine.get("fill_price") or 0)) > 0.01:
            problem = (f"ledger has {mine.get('status')}, {mine.get('filled')} @ "
                       f"₹{mine.get('fill_price') or 0:,.2f}")
        else:
            problem = None
        rows.append({**k, "ok": problem is None, "note": problem or "✓ matches the ledger"})
    today = now_ist().strftime("%Y-%m-%d")
    for order in recorded.values():
        if str(order.get("placed", "")).startswith(today):
            rows.append({"order_id": order["order_id"], "symbol": order["symbol"], "side": order["side"],
                         "qty": order["qty"], "filled": order.get("filled"), "average_price": order.get("fill_price"),
                         "status": order.get("status"), "time": order.get("placed"), "ok": False,
                         "note": "in the ledger but not in Kite's orders"})
    return rows


# ---- the month-end run ----

def kite_free_cash(fresh=False):
    """Free cash in Kite now, or None if it can't be read. Shared with every other strategy in the account."""
    if not kite.logged_in():
        return None
    if fresh or datetime.now().timestamp() - _cash_cache["at"] >= LTP_CACHE_SECONDS:
        try:
            _cash_cache.update(value=kite.available_cash(), at=datetime.now().timestamp())
        except Exception as error:
            log(f"Couldn't read Kite free cash: {error}")
            if fresh:
                return None
    return _cash_cache["value"]


def inr(amount):
    """₹ in Indian digit grouping, e.g. ₹1,50,000 (negative balances keep their sign)."""
    sign, digits = ("-" if amount < 0 else ""), str(round(abs(amount)))
    head, tail = digits[:-3], digits[-3:]
    groups = [head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]
    return f"{sign}₹{','.join(groups + [tail]) if head else tail}"


def leftover_cash():
    """Momentum money in Kite that isn't in any stock: sale money and rounding that earlier rebalances and
    top-ups didn't spend, after Zerodha's charges. Rebalances and top-ups use it automatically; Reinvest
    leftover spends it on its own. Below 0 when charges took more than was left: the next rebalance or
    top-up then spends that much less, so the book pays it back."""
    return ledger.cash()


def cash_to_use(cfg, live):
    """(new money, leftover) for this run: the new money you set (kite_cash_to_use) plus the leftover cash,
    checked against what Kite has free. Other strategies' money in Kite is never counted."""
    if not live:
        return 0.0, 0.0
    allotted, leftover = cfg["kite_cash_to_use"], leftover_cash()
    if allotted <= 0 and leftover <= 0:
        # Nothing to take from Kite's free cash, so it isn't checked. A negative leftover (charges took more
        # than was left) is owed back: the run spends that much less.
        return 0.0, leftover
    free = kite_free_cash(fresh=True)
    if free is None:
        raise RuntimeError("Couldn't check your Kite balance for the cash this run uses. Log in to Kite and run again.")
    if allotted > 0 and allotted > free:
        raise RuntimeError(f"Insufficient balance in Kite: you set {inr(allotted)} of new money, but only "
                           f"{inr(free)} is free. Lower the amount and run again.")
    usable = leftover if leftover < 0 else max(0.0, min(leftover, free - allotted))
    if leftover > 0 and usable < leftover:
        log(f"Only {inr(usable)} of the {inr(leftover)} leftover cash is still free in Kite; using that.")
    return allotted, round(usable, 2)


def build_plan(rows, asof, cfg, live):
    """Per new stock = (holdings at live prices + new money + leftover cash) ÷ num_stocks."""
    positions = {symbol: p["qty"] for symbol, p in ledger.positions().items()}
    first_run = not positions
    fresh, leftover = cash_to_use(cfg, live)
    cash = fresh + leftover
    by_symbol = {r["symbol"]: r for r in rows}
    held_prices = {s: by_symbol[s]["price"] for s in positions if by_symbol.get(s, {}).get("price")}
    missing = [s for s in positions if s not in held_prices]
    if missing and live:
        held_prices.update(kite.ltp(missing))
    for symbol in positions:
        held_prices.setdefault(symbol, ledger.positions()[symbol]["avg_price"])
    # The return so far counts stocks + leftover cash only: the new money isn't recorded as added yet.
    aum_now = sum(q * held_prices[s] for s, q in positions.items()) + leftover
    # The yearly withdrawal happens only on a month-end run; an extra mid-month rebalance never withdraws.
    month_end = asof == universe.last_trading_day(asof.year, asof.month, holiday_set())
    due, ret12 = (False, None) if first_run or not month_end else strategy.withdrawal_due(ledger, asof, aum_now, cfg)
    plan = strategy.make_plan(rows, positions, cash, held_prices, cfg, due)
    plan["new_money"], plan["leftover"] = fresh, leftover
    plan["first_run"] = first_run
    plan["ret12"] = ret12
    for order in plan["sells"] + plan["trims"]:
        order["pnl"] = ledger.sell_pnl(order["symbol"], order["qty"], order["price"])
    plan["sell_pnl"] = round(sum(o["pnl"] for o in plan["sells"] + plan["trims"]), 2)
    return price_plan_charges(plan, cfg)


def price_plan_charges(plan, cfg):
    """Each planned order's charges from Kite's contract note at today's rates (sells and buys priced
    separately, so Kite doesn't treat them as intraday). Left blank if Kite doesn't answer."""
    def trades(orders, side):
        return [{"symbol": o["symbol"], "side": side, "qty": o["qty"], "price": o["price"]} for o in orders]
    sells = plan["sells"] + plan["trims"]
    return strategy.set_charges(plan, executor.actual_charges(kite, trades(sells, "SELL"), cfg, log),
                                executor.actual_charges(kite, trades(plan["buys"], "BUY"), cfg, log), cfg)


def fill_pending_charges():
    """Price any trade whose charges Kite couldn't give at the time. Runs at start-up, after runs and from
    the page now and then."""
    _pending_cache["at"] = datetime.now().timestamp()
    if not ledger.pending_charges() or not kite.logged_in():
        return
    filled = ledger.fill_pending_charges(lambda trades: executor.actual_charges(kite, trades, load_config(), log))
    if filled:
        log(f"Filled in charges for {filled} trade(s) from Kite.")


def check_funds(plan):
    return strategy.funds_check(plan)


def buy_smaller(plan, shortfall, cfg):
    """'Buy smaller': shrink every new buy by the same percentage until it fits the money available, then
    re-price the charges. Returns the shortfall left (0 when it fits)."""
    scale = plan.get("scale", 1.0)
    for _ in range(5):  # whole-share rounding can leave a little over, so a couple of passes settle it
        if shortfall <= 0 or plan["buy_total"] <= 0:
            break
        scale *= max(0.0, (plan["buy_total"] - shortfall) / plan["buy_total"]) * 0.999
        strategy.scale_buys(plan, scale, cfg)
        shortfall = check_funds(plan)
    plan["scale"] = scale
    price_plan_charges(plan, cfg)
    log(f"Buys scaled to {scale:.1%} of full size: {len(plan['buys'])} buys, ₹{plan['buy_total']:,.0f}.")
    return shortfall


def scan_symbols(cfg):
    """(symbols to scan, graduates). The universe, plus any held stock that left it for graduate_index
    (keep_graduates): those are ranked together with the universe, so exit ranks stay comparable."""
    symbols = universe.constituents(cfg["universe_index"], log)
    if not cfg["keep_graduates"]:
        return symbols, set()
    members = set(symbols)
    outside = sorted(s for s in ledger.positions() if s not in members and s not in cfg["exclude_symbols"])
    if not outside:
        return symbols, set()
    try:
        bigger = set(universe.constituents(cfg["graduate_index"], log))
    except RuntimeError as error:
        raise RuntimeError(f"{error} Can't tell whether {', '.join(outside)} graduated to the "
                           f"{cfg['graduate_index']}. Set keep_graduates to false to sell them as left the universe.")
    graduates = {s for s in outside if s in bigger}
    if graduates:
        log(f"Graduated to the {cfg['graduate_index']} (kept in the ranking, never bought fresh): "
            f"{', '.join(sorted(graduates))}.")
    gone = [s for s in outside if s not in graduates]
    if gone:
        log(f"Left the {cfg['universe_index']} and not in the {cfg['graduate_index']}: {', '.join(gone)}.")
    return symbols + sorted(graduates), graduates


def scheduled_already_done(asof):
    """The scheduled month-end run must not place twice on one day: true when this run is the scheduled one
    and a live rebalance already went through on its day. Manual runs are never blocked."""
    return run.get("trigger") == "scheduled" and ledger.executed_on(asof)


def do_scan(asof, mode, force, live):
    cfg = load_config()
    try:
        if not kite.logged_in():
            run.update(stage="login_required", error="Log in to Kite, then press Run scan.")
            log("Kite isn't logged in. Scan stopped until you log in.")
            return
        month = asof.strftime("%Y-%m")
        # A manual run can place orders any market day, as often as you like. The only limit: the scheduled
        # month-end run doesn't place a second time on a day a live rebalance already went through.
        scan_only = mode != "paper" and scheduled_already_done(asof) and not force
        log(f"Scan for {asof:%d %b %Y} ({mode} mode{', replay at that day’s close' if not live else ''}).")
        symbols, graduates = scan_symbols(cfg)
        log(f"{cfg['universe_index']}: {len(symbols) - len(graduates)} stocks"
            f"{f', plus {len(graduates)} held graduate(s)' if graduates else ''}.")
        rows = strategy.scan(kite, symbols, asof, cfg, log, live, graduates=graduates)
        passed = sum(1 for r in rows if r["passed"])
        log(f"Scan done: {passed} of {len(rows)} pass the filters.")
        LAST_SCAN_FILE.write_text(json.dumps({"asof": str(asof), "rows": rows}))
        plan = build_plan(rows, asof, cfg, live)
        shortfall = check_funds(plan)
        run.update(rows=rows, plan=plan, shortfall=shortfall, orders=[], error=None,
                   summary=strategy.deployment_summary(plan, cfg["num_stocks"]))
        log(f"Plan: {len(plan['sells'])} sells, {len(plan['trims'])} withdrawal slices, {len(plan['buys'])} buys, "
            f"₹{plan['target']:,.0f} per new stock, withdrawal ₹{plan['withdrawal']:,.0f}.")
        if mode == "paper" or scan_only:
            run_id = ledger.start_run(month, asof, "paper", plan, plan["aum"], plan["withdrawal"])
            ledger.finish_run(run_id, "paper")
            if scan_only:
                run["stage"] = "scan_only"
                log(f"A live rebalance already went through today ({asof:%d %b}), so the scheduled month-end run "
                    f"was a scan only. Press Run scan to rebalance again.")
            else:
                run["stage"] = "paper_done"
                log("Paper mode: plan logged, no orders placed.")
        elif shortfall > 0 and mode == "auto" and AUTO_MODE_ENABLED:
            # Auto mode never waits for a click: apply "Buy smaller" and carry on.
            short_by = shortfall
            shortfall = buy_smaller(plan, shortfall, cfg)
            run.update(shortfall=shortfall, summary=strategy.deployment_summary(plan, cfg["num_stocks"]))
            if shortfall > 0:
                run["stage"] = "shortfall"
                log(f"Funds short by ₹{short_by:,.0f}: auto mode bought smaller but is still short by "
                    f"₹{shortfall:,.0f} (the withdrawal alone needs more than the money available). "
                    f"Waiting for your choice.")
            else:
                log(f"Funds short by ₹{short_by:,.0f}: auto mode bought smaller, buys scaled to "
                    f"{plan['scale']:.1%}.")
                after_funds_ok()
        elif shortfall > 0:
            run["stage"] = "shortfall"
            log(f"Funds short by ₹{shortfall:,.0f}. Waiting for your choice.")
        else:
            after_funds_ok()
    except Exception as error:
        run.update(stage="error", error=str(error))
        log(f"Scan failed: {error!r}")


def after_funds_ok():
    # Auto places orders by itself only on the month-end run day. Any other day (a Run scan pressed mid-month)
    # it waits for Place orders, like confirm mode.
    if AUTO_MODE_ENABLED and run["mode"] == "auto" and is_month_end_today():
        start_thread(do_execute)
    else:
        run["stage"] = "awaiting_confirm"
        if run["mode"] == "auto":
            log("Auto mode doesn't place orders by itself (it's turned off, or today isn't the month-end run "
                "day). The plan waits: review it and press Place orders if you want it.")
        else:
            log("Plan ready. Review it and press Place orders.")


def do_execute():
    cfg = load_config()
    plan, asof = run["plan"], run["asof"]
    run["stage"] = "executing"
    deposit_id, run_id = None, None
    try:
        if scheduled_already_done(asof) and not run.get("force"):
            raise RuntimeError("A live rebalance already went through today, so the scheduled month-end run "
                               "doesn't place again. Nothing was placed.")
        if now_ist() >= executor.deadline_today(cfg):
            raise RuntimeError(f"It's past the {cfg['order_deadline']} order deadline, so nothing was placed. "
                               f"Run it on a market day before then.")
        # The new money you set counts as funds added, booked before the run so the return doesn't count it
        # as profit. Leftover cash was already counted when it came in.
        fresh = plan.get("new_money", 0.0)
        if fresh:
            deposit_id = ledger.add_cash(fresh, asof, note="New money for the rebalance")
            log(f"{inr(fresh)} of new money recorded as funds added.")
        run_id = ledger.start_run(asof.strftime("%Y-%m"), asof, run["mode"], plan, plan["aum"], plan["withdrawal"])
        run["orders"] = orders = []
        problems = executor.execute(kite, ledger, plan, cfg, run_id, orders, log)
        if not any(o.get("filled") for o in orders):
            # Nothing traded: the month's rebalance hasn't happened, so it mustn't count as done.
            ledger.finish_run(run_id, "nothing_filled", orders)
            if deposit_id:
                ledger.remove_deposit(deposit_id)
            run.update(stage="error", error="No order was filled, so nothing changed. This month's rebalance "
                                            "hasn't happened yet; you can run it again.")
            log(f"FLAG: {run['error']}")
            return
        if plan["withdrawal"]:
            ledger.record_withdrawal(plan["withdrawal"], asof, run_id)
            log(f"Withdrawal of ₹{plan['withdrawal']:,.0f} recorded. Move it out of Kite yourself.")
        fill_pending_charges()
        positions = ledger.positions()
        prices = kite.ltp(positions) if positions else {}
        run["after"] = after = fills_summary(orders, plan, cfg)
        # Leftover cash from the ledger: fill prices and Zerodha's charges for every fill, to the paisa.
        after["idle_after"] = ledger.cash()
        aum_post = sum(p["qty"] * prices.get(s, p["avg_price"]) for s, p in positions.items()) + after["idle_after"]
        ledger.finish_run(run_id, "partial" if problems else "done", orders, aum_post)
        # The allotted cash is spent; the next run uses only what you allot again.
        save_config({**load_config(), "kite_cash_to_use": 0.0})
        run["stage"] = "done"
        log(f"Run complete{' with flagged orders' if problems else ''}. AUM ₹{aum_post:,.0f}; "
            f"Leftover cash ₹{after['idle_after']:,.2f} (after Zerodha's charges) stays in Kite. "
            f"New money for the rebalance reset to ₹0.")
    except Exception as error:
        run.update(stage="error", error=str(error))
        log(f"Execution failed: {error!r}")
        if deposit_id and not any(o.get("filled") for o in run.get("orders") or []):
            ledger.remove_deposit(deposit_id)
            log("Nothing was bought or sold, so the new money is no longer recorded as funds added.")


def fills_summary(orders, plan, cfg):
    """The deployment summary again, at actual fill prices."""
    bought = [o for o in orders if o["side"] == "BUY" and o["filled"]]
    sold = [o for o in orders if o["side"] == "SELL" and o["filled"]]
    deployed = sum(o["filled"] * o["fill_price"] for o in bought)
    proceeds = sum(o["filled"] * o["fill_price"] for o in sold)
    return {
        "stocks_bought": len(bought),
        "per_stock": plan["aum"] / cfg["num_stocks"],
        "deployed": deployed,
        "deployed_pct": deployed / plan["aum"] * 100 if plan["aum"] else 0,
        "proceeds_used": min(proceeds, deployed),
        "fresh_cash_needed": max(0.0, deployed - proceeds - plan["cash"]),
        "idle_after": plan["cash"] + proceeds - deployed - plan["withdrawal"],
    }


def start_thread(target, *args):
    threading.Thread(target=target, args=args, daemon=True).start()


def start_run(asof=None, mode=None, force=False, trigger="manual"):
    with run_lock:
        if run["stage"] in BUSY:
            raise HTTPException(409, "A run is already in progress.")
        if topup["running"]:
            raise HTTPException(409, "A top-up is placing orders. Run the scan once it finishes.")
        cfg = load_config()
        if mode is not None and mode not in MODES:
            raise HTTPException(400, f"{mode} mode is turned off.")
        live = asof is None or asof >= now_ist().date()
        asof = asof or now_ist().date()
        mode = "paper" if not live else (mode or cfg["mode"])
        if live and mode == cfg["mode"]:
            missed_scan["message"] = None  # you pressed Run scan: the missed scan is running now
        run.clear()
        run.update(stage="scanning", asof=asof, mode=mode, force=force, trigger=trigger, started=now_ist())
    start_thread(do_scan, asof, mode, force, live)


# ---- scheduler ----

scheduler = BackgroundScheduler(timezone=IST)


def is_month_end_today():
    today = now_ist().date()
    return today == universe.last_trading_day(today.year, today.month, holiday_set())


def scheduled_prefetch():
    if not is_month_end_today():
        return
    if not kite.logged_in():
        log("Month-end today but Kite isn't logged in. Log in before the scan.")
        return
    try:
        cfg = load_config()
        symbols, _ = scan_symbols(cfg)
        strategy.load_candles(kite, symbols, now_ist().date(), cfg, log)
        log("Candles ready for today's scan.")
    except Exception as error:
        log(f"Prefetch failed ({error!r}). The scan will download them instead.")


def scheduled_scan():
    if not is_month_end_today():
        return
    log("Month-end: starting the scheduled scan.")
    try:
        start_run(trigger="scheduled")
    except HTTPException as error:
        log(f"Scheduled scan skipped: {error.detail}")


def check_missed_scan(cfg):
    """At start-up: if today is the month-end run day, scan_time has passed and this month's scan hasn't
    run, say so on the page and in the log. Nothing runs by itself: you decide whether to press Run scan."""
    now = now_ist()
    today = now.date()
    if not is_month_end_today() or now.strftime("%H:%M") < cfg["scan_time"]:
        return
    month = today.strftime("%Y-%m")
    todays = [r for r in ledger.runs() if r["asof"] == str(today) and r["mode"] not in ("exit", "topup")]
    if cfg["mode"] == "paper":
        done = any(r["status"] == "paper" for r in todays)
    else:
        done = ledger.executed_on(today)  # a mid-month rebalance doesn't replace the month-end run
    if done:
        return
    unfinished = [r for r in todays if r["status"] == "planned" and r["mode"] != "paper"]
    late = now.strftime("%H:%M") >= cfg["order_deadline"]
    message = (f"Month-end scan not run: the app started at {now:%H:%M} IST, after today's scan time "
               f"({cfg['scan_time']}), and {month}'s scan hasn't run. It will not run by itself. ")
    if unfinished:
        message += (f"A {unfinished[0]['mode']} run started at {unfinished[0]['ts'][11:16]} didn't finish (the app "
                    "stopped while placing orders): check Kite's orders and the Orders tab before running again. ")
    message += (f"It's past the {cfg['order_deadline']} order deadline: any order the bot tries today is skipped."
                if late else
                f"Press Run scan to run it now (orders stop at {cfg['order_deadline']}), or leave it for this month.")
    missed_scan["message"] = message
    log(f"FLAG: {message}")


def schedule_jobs(cfg):
    scan = tuple(map(int, cfg["scan_time"].split(":")))
    prefetch = tuple(map(int, cfg["prefetch_time"].split(":")))
    for job_id, func, at in (("scan", scheduled_scan, scan), ("prefetch", scheduled_prefetch, prefetch)):
        scheduler.add_job(func, "cron", day_of_week="mon-fri", hour=at[0], minute=at[1], id=job_id,
                          replace_existing=True, misfire_grace_time=600)


# ---- views ----

def portfolio_view(cfg, ranks, graduates=()):
    positions = ledger.positions()
    cash = cfg["kite_cash_to_use"]
    prices = cached_ltp(positions)
    snapshot = kite_snapshot()
    rows, value_total = [], 0.0
    for symbol, p in sorted(positions.items()):
        ltp = prices.get(symbol)
        value = p["qty"] * (ltp or p["avg_price"])
        value_total += value
        kite_ok, kite_note = holding_check(symbol, p, snapshot)
        rows.append({"symbol": symbol, "qty": p["qty"], "avg_price": p["avg_price"], "ltp": ltp, "value": value,
                     "pnl_pct": (ltp / p["avg_price"] - 1) * 100 if ltp else None, "rank": ranks.get(symbol),
                     "entry_date": p["entry_date"], "kite_ok": kite_ok, "kite_note": kite_note,
                     "graduate_note": strategy.graduate_note(cfg) if symbol in graduates else None})
    leftover = ledger.cash()  # the real figure, after charges (can dip below 0 if charges overdrew it)
    # Momentum value for the return: stocks + leftover cash. New money set for the next run isn't added yet.
    aum = value_total + leftover
    today = now_ist().date()
    mismatches = [r["symbol"] for r in rows if r["kite_ok"] is False]
    return {"rows": rows, "aum": aum, "cash": cash, "kite_free": kite_free_cash(), "value": value_total,
            "leftover": leftover, "reinvest_min": REINVEST_MIN, "topup_running": topup["running"],
            "kite_checked": snapshot is not None, "kite_mismatches": mismatches,
            "ret12": strategy.twelve_month_return(ledger, today, aum), "cagr": strategy.cagr(ledger, aum),
            "xirr": strategy.investor_xirr(ledger, aum, today)}


def previous_closes(symbols):
    """Each symbol's close on the last trading day before today, from Kite's daily candles. Read once a day."""
    today = now_ist().date()
    with _prev_close_lock:
        if _prev_close_cache["day"] != today:
            _prev_close_cache.update(day=today, closes={})
        closes = _prev_close_cache["closes"]
        for symbol in sorted(set(symbols) - set(closes)):
            try:
                frame = kite.daily_candles(symbol, today - timedelta(days=10), today - timedelta(days=1))
                frame = frame[frame.index.date < today]
                closes[symbol] = float(frame["close"].iloc[-1]) if not frame.empty else None
            except Exception as error:
                log(f"Couldn't read yesterday's close for {symbol}: {error}")
        return dict(closes)


def today_pnl(open_trades, prices):
    """Today's move on stocks still held, like Kite's day P&L: from yesterday's close, or from the buy price
    for anything bought today. None until Kite prices are available."""
    if not open_trades or not prices:
        return None
    today = str(now_ist().date())
    closes = previous_closes({t["symbol"] for t in open_trades if t["entry_date"] != today})
    total = 0.0
    for t in open_trades:
        ltp = prices.get(t["symbol"])
        base = t["entry_price"] if t["entry_date"] == today else closes.get(t["symbol"])
        if ltp is None or base is None:
            continue
        total += (ltp - base) * t["qty"]
    return total


def pnl_view(cfg):
    trades = ledger.trades()
    prices = cached_ltp({t["symbol"] for t in trades if not t["exit_date"]})
    rows = []
    for t in trades:
        # P&L is the price move only, like Kite; estimated charges are reported separately
        booked = unrealized = 0.0
        parts = [t["entry_charges"]] + ([t["exit_charges"]] if t["exit_date"] else [])
        pending = any(c is None for c in parts)  # Kite couldn't price it yet; filled in automatically later
        charges = sum(c for c in parts if c is not None)  # sell-side charges only once it's actually sold
        if t["exit_date"]:
            booked = (t["exit_price"] - t["entry_price"]) * t["qty"]
        else:
            ltp = prices.get(t["symbol"], t["entry_price"])
            unrealized = (ltp - t["entry_price"]) * t["qty"]
        rows.append({**t, "booked": booked, "unrealized": unrealized, "charges": charges, "charges_pending": pending,
                     "total": booked + unrealized - charges,
                     "ltp": prices.get(t["symbol"]) if not t["exit_date"] else None})
    totals = {k: sum(r[k] for r in rows) for k in ("booked", "unrealized", "charges")}
    # Cost of the lots already sold: the base for the realized P&L %.
    totals["booked_cost"] = sum(r["entry_price"] * r["qty"] for r in rows if r["exit_date"])
    totals["total"] = totals["booked"] + totals["unrealized"] - totals["charges"]
    totals["today"] = today_pnl([t for t in trades if not t["exit_date"]], prices)
    return {"rows": rows, "totals": totals}


def ledger_view(portfolio, pnl):
    totals = ledger.totals()
    positions = ledger.positions()
    entries = list(reversed(ledger.journal()))
    return {
        "cards": {
            "cash": portfolio["cash"],
            "invested": sum(p["qty"] * p["avg_price"] for p in positions.values()),
            "market_value": portfolio["value"],
            "aum": portfolio["aum"],
            "funds_added": totals.get("deposit", 0),
            "leftover": portfolio["leftover"],
            "withdrawn": -totals.get("withdrawal", 0),
            "booked": pnl["totals"]["booked"],
            "booked_cost": pnl["totals"]["booked_cost"],
            "unrealized": pnl["totals"]["unrealized"],
            "today": pnl["totals"]["today"],
            "total": pnl["totals"]["total"],
            "charges": pnl["totals"]["charges"],
            "cagr": portfolio["cagr"],
        },
        "journal": entries,
    }


def runs_view():
    result = []
    for r in ledger.runs():
        plan = json.loads(r["plan"] or "{}")
        result.append({
            "id": r["id"], "month": r["month"], "asof": r["asof"], "ts": r["ts"], "mode": r["mode"],
            "status": r["status"], "aum_pre": r["aum_pre"], "aum_post": r["aum_post"], "withdrawal": r["withdrawal"],
            "sells": [{k: o.get(k) for k in ("symbol", "qty", "price", "reason")}
                      for o in plan.get("sells", []) + plan.get("trims", [])],
            "buys": [{k: o.get(k) for k in ("symbol", "qty", "price", "rank")} for o in plan.get("buys", [])],
            "graduates": plan.get("graduates", []),
            "fills": [{k: o.get(k) for k in ("side", "symbol", "qty", "filled", "fill_price", "status", "message")}
                      for o in json.loads(r["fills"] or "[]")],
        })
    return result


# ---- routes ----

app = FastAPI()


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/state")
def state():
    cfg = load_config()
    logged_in = kite.logged_in()
    if logged_in and datetime.now().timestamp() - _pending_cache["at"] >= PENDING_RETRY_SECONDS:
        fill_pending_charges()
    rows = run.get("rows") or last_scan.get("rows", [])
    ranks = {r["symbol"]: r["rank"] for r in rows}
    graduates = {r["symbol"] for r in rows if r.get("graduate")}
    portfolio = portfolio_view(cfg, ranks, graduates)
    pnl = pnl_view(cfg)
    held = set(ledger.positions())
    try:
        next_run = universe.next_month_end_run(now_ist(), cfg["scan_time"], holiday_set())
    except Exception:
        next_run = None
    public_run = {k: v for k, v in run.items() if k != "rows"}
    history = ledger.order_history()
    live_orders = ((run.get("orders", []) if run.get("stage") == "executing" else [])
                   + [order for orders in exit_orders for order in orders])
    return {
        "header": {"configured": kite.configured(), "logged_in": logged_in, "user": kite.user if logged_in else None,
                   "login_url": LOGIN_PAGE_URL, "mode": cfg["mode"],
                   "next_run": next_run.isoformat() if next_run else None,
                   "month_end_today": is_month_end_today(), "missed_scan": missed_scan["message"]},
        "portfolio": portfolio,
        "pnl": pnl,
        "ledger": ledger_view(portfolio, pnl),
        "runs": runs_view(),
        "run": public_run,
        "scan": [{**r, "held": r["symbol"] in held,
                  "graduate_note": strategy.graduate_note(cfg) if r.get("graduate") else None} for r in rows],
        "scan_asof": str(run["asof"]) if run.get("rows") else last_scan.get("asof"),
        "live_orders": live_orders,
        "order_history": history,
        "kite_orders_today": orders_check(history + live_orders, kite_snapshot()),
        "config": cfg,
        "fields": {k: v[1] for k, v in FIELDS.items()},
        "log": list(log_lines),
    }


@app.post("/api/scan")
def scan(body: dict = Body(default={})):
    asof = None
    if body.get("asof"):
        try:
            asof = date.fromisoformat(body["asof"])
        except ValueError:
            raise HTTPException(400, "Date must be YYYY-MM-DD.")
    start_run(asof=asof, mode=body.get("mode"), force=bool(body.get("force")))
    return {"ok": True}


@app.post("/api/funds")
def funds(body: dict = Body(...)):
    if run.get("stage") != "shortfall":
        raise HTTPException(409, "There's no funds shortfall to resolve.")
    cfg = load_config()
    action = body.get("action")
    plan = run["plan"]
    if action == "cancel":
        run["stage"] = "cancelled"
        log("Run cancelled at the funds check.")
        return {"ok": True}
    if action == "recheck":
        # A new "Kite cash to use" amount resizes every new buy; it's checked against Kite's free cash.
        if body.get("cash_to_use") not in (None, ""):
            cfg = set_cash_to_use(body["cash_to_use"])
        try:
            plan = run["plan"] = build_plan(run["rows"], run["asof"], cfg, live=True)
        except RuntimeError as error:
            raise HTTPException(400, str(error))
        log(f"Rechecked: new money ₹{plan['new_money']:,.0f} + leftover ₹{plan['leftover']:,.0f}, "
            f"₹{plan['target']:,.0f} per new stock.")
        shortfall = check_funds(plan)
    elif action == "smaller":
        shortfall = buy_smaller(plan, run["shortfall"], cfg)
    else:
        raise HTTPException(400, "Unknown action.")
    run["shortfall"] = shortfall
    run["summary"] = strategy.deployment_summary(plan, cfg["num_stocks"])
    if shortfall > 0:
        log(f"Still short by ₹{shortfall:,.0f}.")
    else:
        after_funds_ok()
    return {"ok": True}


@app.post("/api/confirm")
def confirm():
    with run_lock:
        if run.get("stage") != "awaiting_confirm":
            raise HTTPException(409, "There's no plan waiting for confirmation.")
        run["stage"] = "executing"
    start_thread(do_execute)
    return {"ok": True}


@app.post("/api/cancel")
def cancel():
    if run.get("stage") in BUSY:
        raise HTTPException(409, "Can't cancel while scanning or executing.")
    run["stage"] = "cancelled"
    log("Plan cancelled.")
    return {"ok": True}


@app.post("/api/exit")
def exit_now(body: dict = Body(...)):
    cfg = load_config()
    symbol = str(body.get("symbol", "")).upper()
    position = ledger.positions().get(symbol)
    if not position:
        raise HTTPException(400, f"{symbol} isn't in the momentum book.")
    if run.get("stage") in BUSY:
        raise HTTPException(409, "Wait for the current run to finish.")
    if cfg["mode"] == "paper":
        log(f"Paper mode: would sell {position['qty']} {symbol} now (Exit now).")
        return {"ok": True}
    if not kite.logged_in():
        raise HTTPException(400, "Log in to Kite first.")
    log(f"Exit now: selling {position['qty']} {symbol}.")
    start_thread(do_exit, symbol, position["qty"], cfg)
    return {"ok": True}


def do_exit(symbol, qty, cfg):
    """Exit now: sell the whole position, and keep the order in the order history (it isn't a month-end run)."""
    today = now_ist().date()
    item = {"symbol": symbol, "qty": qty, "reason": "manual exit"}
    run_id = ledger.start_run(today.strftime("%Y-%m"), today, "exit", {"sells": [item], "buys": [], "trims": []},
                              None, 0)
    orders = []
    exit_orders.append(orders)
    try:
        executor.sell(kite, ledger, [item], cfg, orders, log, run_id)
    finally:
        problems = [o for o in orders if o["status"] != "COMPLETE"]
        ledger.finish_run(run_id, "partial" if problems else "done", orders)
        exit_orders[:] = [running for running in exit_orders if running is not orders]
        fill_pending_charges()


@app.post("/api/add-stock")
def add_stock(body: dict = Body(...)):
    cfg = load_config()
    try:
        symbol = str(body["symbol"]).strip().upper()
        qty = int(body["qty"])
        price = float(body["price"])
        day = date.fromisoformat(body["date"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(400, "Fill symbol, quantity, price and date.")
    if qty <= 0 or price <= 0 or not symbol:
        raise HTTPException(400, "Quantity and price must be positive.")
    if symbol in cfg["exclude_symbols"] or kite.is_etf(symbol):
        raise HTTPException(400, f"{symbol} is excluded or an ETF, so it can't join the momentum book.")
    ledger.add_stock(symbol, qty, price, day)
    log(f"Added {qty} {symbol} @ ₹{price:,.2f} ({day}) to the momentum book.")
    return {"ok": True}


def topup_window(cfg):
    """None when top-up orders can go out now, else the reason they can't."""
    now = now_ist()
    if not universe.is_trading_day(now.date(), holiday_set()):
        return "The market is closed today."
    if now.strftime("%H:%M") < "09:15":
        return "The market opens at 09:15."
    if now >= executor.deadline_today(cfg):
        return f"It's past the {cfg['order_deadline']} order deadline."
    return None


@app.post("/api/topup")
def topup_preview(body: dict = Body(...)):
    """Step 1 of Top up now / Reinvest leftover: split new money + leftover cash equally across every held stock
    at live prices. Nothing is placed. Only the new money counts as funds added."""
    cfg = load_config()
    reinvest = bool(body.get("reinvest"))
    if reinvest:
        new = 0.0
    else:
        try:
            new = float(body["amount"])
        except (KeyError, ValueError, TypeError):
            raise HTTPException(400, "Enter the top-up amount in rupees.")
        if new <= 0:
            raise HTTPException(400, "Enter the top-up amount in rupees.")
    leftover = leftover_cash()
    if reinvest and leftover < REINVEST_MIN:
        raise HTTPException(400, f"Leftover cash is {inr(leftover)}; Reinvest leftover needs at least "
                                 f"{inr(REINVEST_MIN)}. Smaller amounts go into the next rebalance or top-up.")
    positions = ledger.positions()
    if not positions:
        raise HTTPException(400, "The momentum book holds no stocks yet: the first run buys them.")
    if not kite.logged_in():
        raise HTTPException(400, "Log in to Kite first.")
    free = kite_free_cash(fresh=True)
    if free is None:
        raise HTTPException(400, "Couldn't read your Kite balance. Try again.")
    reserved = cfg["kite_cash_to_use"]  # new money set for the next rebalance stays put
    available = free - reserved
    if new > available:
        raise HTTPException(400, f"Insufficient balance in Kite: {inr(free)} free"
                                 + (f", of which {inr(reserved)} is set for the next rebalance" if reserved else "")
                                 + f", so at most {inr(max(available, 0))} of new money can go into a top-up.")
    # A negative leftover (charges took more than was left) is paid back from the new money first.
    leftover_used = leftover if leftover < 0 else round(max(0.0, min(leftover, available - new)), 2)
    if leftover > 0 and leftover_used < leftover:
        log(f"Only {inr(leftover_used)} of the {inr(leftover)} leftover cash is still free in Kite; using that.")
    amount = new + leftover_used
    try:
        prices = kite.ltp(list(positions))
    except Exception as error:
        raise HTTPException(400, f"Couldn't read live prices from Kite: {error}")
    def priced(budget):
        buys, left = strategy.topup_buys(budget, positions, prices)
        trades = [{"symbol": b["symbol"], "side": "BUY", "qty": b["qty"], "price": b["price"]} for b in buys]
        for buy, charges in zip(buys, executor.actual_charges(kite, trades, cfg, log)):
            buy["charges"] = charges
        return buys, left, sum(b["charges"] or 0 for b in buys)

    buys, left, charges = priced(amount)
    if charges > left:  # charges come out of the same money: leave room for them
        buys, _, charges = priced(amount - charges)
    left = round(amount - sum(b["amount"] for b in buys) - charges, 2)  # stays as leftover cash, after charges
    if not buys:
        raise HTTPException(400, f"{inr(amount)} doesn't buy a single share of any holding.")
    known = [b["charges"] for b in buys if b["charges"] is not None]
    plan = {"kind": "reinvest" if reinvest else "topup", "amount": amount, "new_money": new,
            "leftover_used": leftover_used, "buys": buys, "buy_total": sum(b["amount"] for b in buys), "left": left,
            "charges": sum(known) if known else None, "free": free, "reserved": reserved,
            "missing": sorted(s for s in positions if not prices.get(s)),
            "skipped": sorted(s for s in positions if prices.get(s) and s not in {b["symbol"] for b in buys}),
            "paper": cfg["mode"] == "paper",
            "blocked": topup_window(cfg), "at": datetime.now().timestamp()}
    if plan["buy_total"] + (plan["charges"] or 0) > available:
        raise HTTPException(400, f"The buys plus charges ({inr(plan['buy_total'] + (plan['charges'] or 0))}) need "
                                 f"more than the {inr(available)} available. Top up a little less.")
    topup["plan"] = plan
    log(f"{'Reinvest' if reinvest else 'Top-up'} preview: {inr(new)} new money + {inr(leftover_used)} leftover = "
        f"{inr(amount)} across {len(buys)} stocks, {inr(plan['buy_total'])} in shares, {inr(left)} left over.")
    return plan


@app.post("/api/topup/confirm")
def topup_confirm():
    """Top up, step 2: buy the previewed shares, then record the amount as funds added."""
    cfg = load_config()
    with run_lock:
        plan = topup["plan"]
        if not plan:
            raise HTTPException(409, "There's no top-up waiting. Press Top up again.")
        if datetime.now().timestamp() - plan["at"] > TOPUP_PREVIEW_SECONDS:
            topup["plan"] = None
            raise HTTPException(409, "That preview is over 10 minutes old. Press Top up again for fresh prices.")
        if run.get("stage") in BUSY or topup["running"]:
            raise HTTPException(409, "Wait for the current run to finish.")
        if cfg["mode"] == "paper":
            topup["plan"] = None
            log(f"Paper mode: would invest {inr(plan['amount'])} ({len(plan['buys'])} buys). Nothing placed or recorded.")
            return {"ok": True, "paper": True}
        why = topup_window(cfg)
        if why:
            raise HTTPException(400, f"{why} Top up during market hours.")
        if not kite.logged_in():
            raise HTTPException(400, "Log in to Kite first.")
        topup.update(plan=None, running=True)
    start_thread(do_topup, plan, cfg)
    return {"ok": True}


@app.post("/api/topup/cancel")
def topup_cancel():
    topup["plan"] = None
    return {"ok": True}


def do_topup(plan, cfg):
    """Place the top-up / reinvest buys. The new money is recorded as funds added once any buy fills; the
    leftover cash used was counted when it came in. What isn't spent stays as leftover cash. Kept in the order
    history, but it isn't a month-end run."""
    today = now_ist().date()
    name = "Reinvest" if plan["kind"] == "reinvest" else "Top-up"
    run_id = ledger.start_run(today.strftime("%Y-%m"), today, "topup",
                              {"sells": [], "trims": [], "buys": plan["buys"], "kind": plan["kind"],
                               "new_money": plan["new_money"], "leftover_used": plan["leftover_used"]}, None, 0)
    orders = []
    exit_orders.append(orders)
    try:
        log(f"{name}: placing {len(plan['buys'])} buy orders for {inr(plan['amount'])}.")
        executor.buy(kite, ledger, plan["buys"], cfg, orders, log, run_id)
    finally:
        if any(o.get("filled") for o in orders):
            if plan["new_money"]:
                ledger.add_cash(plan["new_money"], today, note="Top-up")
            spent = sum(o["filled"] * o["fill_price"] for o in orders if o.get("filled"))
            log(f"{name} done: {inr(spent)} bought; {inr(plan['new_money'])} recorded as funds added; "
                f"leftover cash now ₹{ledger.cash():,.2f} (after Zerodha's charges).")
        else:
            log(f"FLAG: {name}: no buy filled, so nothing was recorded.")
        problems = [o for o in orders if o["status"] != "COMPLETE" or o["filled"] < o["qty"]]
        for order in problems:
            log(f"FLAG: BUY {order['symbol']} {order['status']} ({order['filled']}/{order['qty']} filled) "
                f"{order['message']}")
        ledger.finish_run(run_id, "partial" if problems else "done", orders)
        exit_orders[:] = [running for running in exit_orders if running is not orders]
        topup["running"] = False
        fill_pending_charges()


def set_cash_to_use(amount):
    """Save a new 'Kite cash to use', refusing more than Kite has free right now."""
    try:
        amount = float(amount or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Enter the cash to use as a number of rupees.")
    if amount < 0:
        raise HTTPException(400, "The cash to use can't be negative.")
    if amount:
        free = kite_free_cash(fresh=True)
        if free is None:
            raise HTTPException(400, "Couldn't check your Kite balance. Log in to Kite first, then press Set again.")
        if amount > free:
            raise HTTPException(400, f"Insufficient balance in Kite: only {inr(free)} is free, "
                                     f"so {inr(amount)} can't be used.")
    cfg = {**load_config(), "kite_cash_to_use": amount}
    save_config(cfg)
    log(f"New money for the next rebalance set to {inr(amount)}.")
    return cfg


@app.post("/api/cash-to-use")
def cash_to_use_route(body: dict = Body(...)):
    set_cash_to_use(body.get("amount"))
    return {"ok": True}


@app.post("/api/config")
def update_config(body: dict = Body(...)):
    global CONFIG
    cfg, errors = validate_config({**load_config(), **body})
    if errors:
        raise HTTPException(400, "; ".join(errors))
    if cfg["kite_cash_to_use"] != load_config()["kite_cash_to_use"]:
        set_cash_to_use(cfg["kite_cash_to_use"])
    save_config(cfg)
    CONFIG = cfg
    _holiday_cache["day"] = None
    schedule_jobs(cfg)
    log("Settings saved.")
    return {"ok": True}


def main():
    strategy.clean_candle_cache(log)
    delete_old_logs()
    fill_pending_charges()
    schedule_jobs(CONFIG)
    scheduler.add_job(delete_old_logs, "cron", hour=0, minute=30, id="log_cleanup", replace_existing=True)
    scheduler.start()
    local_url = f"http://{HOST}:{PORT}"
    log(f"Momentum bot listening on {local_url}; open it at {PAGE_URL} (via tailscale serve). "
        f"Kite token file: {kite.token_file}. Kite login: {LOGIN_PAGE_URL}.")
    check_missed_scan(CONFIG)
    # A browser only where there's a screen (the PC); never on the server.
    has_display = os.name == "nt" or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if has_display and "--no-browser" not in sys.argv:
        webbrowser.open(local_url)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
