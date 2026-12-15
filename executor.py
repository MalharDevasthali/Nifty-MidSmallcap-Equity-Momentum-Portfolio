"""Order placement: sells first, wait for fills, then buys. CNC market orders only.

Safety checks before every order: never an excluded symbol or an ETF, never a sell outside the momentum
book, never more than the ledger quantity, and never more than Kite actually holds. Orders still open at
order_deadline are cancelled and flagged.
"""
import time
from datetime import datetime

import universe
from kite_client import now_ist

POLL_SECONDS = 2
TERMINAL = {"COMPLETE", "REJECTED", "CANCELLED"}


def deadline_today(cfg):
    hour, minute = map(int, cfg["order_deadline"].split(":"))
    return now_ist().replace(hour=hour, minute=minute, second=0, microsecond=0)


def _blocked(kite, symbol, cfg):
    if symbol in set(cfg["exclude_symbols"]):
        return "excluded symbol"
    if kite.is_etf(symbol):
        return "ETF"
    return None


def _place(kite, orders, order, side, cfg, log):
    if now_ist() >= deadline_today(cfg):
        order.update(status="SKIPPED", message=f"past {cfg['order_deadline']}")
        log(f"{side} {order['symbol']} skipped: past the {cfg['order_deadline']} order deadline.")
        orders.append(order)  # kept, so the run sees it wasn't placed
        return
    order["placed"] = now_ist().strftime("%Y-%m-%d %H:%M")
    try:
        order["order_id"] = kite.place_market_order(order["symbol"], side, order["qty"])
        order["status"] = "OPEN"
        log(f"{side} {order['qty']} {order['symbol']} placed (order {order['order_id']}).")
    except Exception as error:
        order.update(status="REJECTED", message=str(error))
        log(f"{side} {order['symbol']} was rejected: {error}")
    orders.append(order)


def _wait(kite, orders, cfg, log):
    """Poll until every order is complete, rejected or cancelled; cancel what's still open at the deadline."""
    while True:
        pending = [o for o in orders if o.get("order_id") and o["status"] not in TERMINAL]
        if not pending:
            return
        for order in pending:
            try:
                state = kite.order_status(order["order_id"])
            except Exception as error:
                log(f"Couldn't read order {order['order_id']} ({error}). Retrying.")
                continue
            order.update(status=state["status"], filled=state["filled"], fill_price=state["average_price"],
                         message=state["message"])
            if state["status"] in TERMINAL and state["status"] != "COMPLETE":
                log(f"{order['side']} {order['symbol']}: {state['status']} {state['message']}")
        if now_ist() >= deadline_today(cfg):
            for order in [o for o in orders if o.get("order_id") and o["status"] not in TERMINAL]:
                try:
                    kite.cancel_order(order["order_id"])
                except Exception as error:
                    log(f"Couldn't cancel order {order['order_id']}: {error}")
                order.update(status="UNFILLED", message=f"still open at {cfg['order_deadline']}, cancelled")
                log(f"{order['side']} {order['symbol']} unfilled at the deadline. Cancelled.")
            return
        time.sleep(POLL_SECONDS)


def actual_charges(kite, trades, cfg, log):
    """Charges for each trade ({symbol, side, qty, price}), plus the DP charge on each sell:
    1. Kite's contract note at today's rates;
    2. if Kite doesn't answer, the rates published on zerodha.com/charges;
    3. if neither is available, None: the charges stay pending and are filled in later, never guessed.
    Pass only one side per call: a buy and a sell of the same stock together would be priced as intraday."""
    if not trades:
        return []
    try:
        charges = kite.trade_charges(trades)
    except Exception as error:
        rates = universe.charge_rates(log)
        if not rates:
            log(f"Couldn't get charges from Kite ({error}) or zerodha.com. Marked pending; filled in later.")
            return [None] * len(trades)
        log(f"Kite's charges API didn't answer ({error}). Used the rates published on zerodha.com/charges.")
        charges = [universe.charges_from_rates(t, rates) for t in trades]
    dp = universe.dp_charge(cfg["dp_charge_per_sell"], log) if any(t["side"] == "SELL" for t in trades) else 0
    return [c + (dp if t["side"] == "SELL" else 0) for c, t in zip(charges, trades)]


def _record_fills(kite, ledger, orders, cfg, run_id, log):
    today = now_ist().date()
    fills = [o for o in orders if not o.get("recorded") and o.get("filled")]
    trades = [{"symbol": o["symbol"], "side": o["side"], "qty": o["filled"], "price": o["fill_price"]} for o in fills]
    for order, charges in zip(fills, actual_charges(kite, trades, cfg, log)):
        if order["side"] == "SELL":
            ledger.record_sell(order["symbol"], order["filled"], order["fill_price"], today, charges, run_id,
                               note=order.get("reason"))
        else:
            ledger.record_buy(order["symbol"], order["filled"], order["fill_price"], today, charges, run_id)
        order["recorded"] = True
        order["charges"] = charges
        log(f"Filled: {order['side']} {order['filled']} {order['symbol']} @ ₹{order['fill_price']:.2f} "
            f"(charges {'pending' if charges is None else f'₹{charges:,.2f}'})")


def sell(kite, ledger, items, cfg, orders, log, run_id=None):
    """Sell each {symbol, qty, reason}, capped at the ledger quantity and at what Kite holds."""
    positions = ledger.positions()
    holdings = kite.holdings()
    batch = []
    for item in items:
        symbol = item["symbol"]
        order = {"side": "SELL", "symbol": symbol, "qty": item["qty"], "reason": item.get("reason"),
                 "status": "PENDING", "filled": 0, "fill_price": 0, "message": ""}
        blocked = _blocked(kite, symbol, cfg)
        if blocked or symbol not in positions:
            order.update(status="BLOCKED", message=blocked or "not in the momentum book")
            log(f"SELL {symbol} blocked: {order['message']}.")
            orders.append(order)
            continue
        qty = min(item["qty"], positions[symbol]["qty"])
        kite_qty = holdings.get(symbol, 0)
        if kite_qty < qty:
            log(f"SELL {symbol}: ledger says {qty}, Kite holds only {kite_qty}. Selling {kite_qty}.")
            order["message"] = f"Kite holds only {kite_qty}"
            qty = kite_qty
        if qty <= 0:
            order.update(status="BLOCKED", qty=0, message="nothing to sell in Kite")
            orders.append(order)
            continue
        order["qty"] = qty
        _place(kite, batch, order, "SELL", cfg, log)
    orders.extend(batch)
    _wait(kite, batch, cfg, log)
    _record_fills(kite, ledger, batch, cfg, run_id, log)


def buy(kite, ledger, items, cfg, orders, log, run_id=None):
    batch = []
    for item in items:
        order = {"side": "BUY", "symbol": item["symbol"], "qty": item["qty"], "reason": item.get("reason"),
                 "status": "PENDING", "filled": 0, "fill_price": 0, "message": ""}
        blocked = _blocked(kite, item["symbol"], cfg)
        if blocked:
            order.update(status="BLOCKED", message=blocked)
            log(f"BUY {item['symbol']} blocked: {blocked}.")
            orders.append(order)
            continue
        _place(kite, batch, order, "BUY", cfg, log)
    orders.extend(batch)
    _wait(kite, batch, cfg, log)
    _record_fills(kite, ledger, batch, cfg, run_id, log)


def execute(kite, ledger, plan, cfg, run_id, orders, log):
    """Run the plan: all sells (including withdrawal slices), then all buys. Returns the problem orders."""
    sells = plan["sells"] + plan["trims"]
    if sells:
        log(f"Placing {len(sells)} sell orders.")
        sell(kite, ledger, sells, cfg, orders, log, run_id)
    if plan["buys"]:
        log(f"Placing {len(plan['buys'])} buy orders.")
        buy(kite, ledger, plan["buys"], cfg, orders, log, run_id)
    problems = [o for o in orders if o["status"] != "COMPLETE" or o["filled"] < o["qty"]]
    for order in problems:
        log(f"FLAG: {order['side']} {order['symbol']} {order['status']} "
            f"({order['filled']}/{order['qty']} filled) {order['message']}")
    return problems
