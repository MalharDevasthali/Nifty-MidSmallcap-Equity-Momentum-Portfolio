"""The momentum ledger (SQLite): the only source of truth for what the momentum book owns.

Other holdings (ETFs, other strategies) share the Kite account, so nothing here is read from Kite.
  journal  every cash movement: deposit, buy, sell, withdrawal, charges (amount is the signed cash effect).
           Charges are Zerodha's, from Kite's contract note at the fill price; they come out of leftover cash,
           as they do in Kite.
  trades   one row per position lot: entry, and exit once sold (a partial sale splits the row)
  runs     each run (month-end or an extra mid-month rebalance) with its plan, fills and AUM before/after
"""
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))

BASE_DIR = Path(__file__).resolve().parent
DB_FILE = BASE_DIR / "data" / "ledger.db"
CHARGES_NOTE = {"BUY": "Buy charges", "SELL": "Sell charges incl. DP"}
PENDING_NOTE = {"BUY": "Buy charges pending", "SELL": "Sell charges pending"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY, ts TEXT, date TEXT, kind TEXT, symbol TEXT,
    qty INTEGER, price REAL, amount REAL, run_id INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, symbol TEXT, qty INTEGER,
    entry_date TEXT, entry_price REAL, entry_charges REAL,
    exit_date TEXT, exit_price REAL, exit_charges REAL, source TEXT);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, month TEXT, asof TEXT, ts TEXT, mode TEXT, status TEXT,
    plan TEXT, fills TEXT, aum_pre REAL, aum_post REAL, withdrawal REAL, recorded_ts TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _charges_in_cash(db):
    """One-time switch: charges used to be kept out of cash and taken off each run's AUM only inside the return
    calculation. Now they come out of cash, so every stored AUM becomes AUM net of the charges booked by then,
    which leaves every return exactly as it was."""
    if db.execute("SELECT 1 FROM meta WHERE key = 'charges_in_cash'").fetchone():
        return
    paid = "SELECT COALESCE(SUM(amount), 0) FROM journal WHERE kind = 'charges' AND ts <= runs.{}"
    with db:
        db.execute(f"UPDATE runs SET aum_pre = aum_pre + ({paid.format('ts')}) WHERE aum_pre IS NOT NULL")
        db.execute(f"UPDATE runs SET aum_post = aum_post + ({paid.format('recorded_ts')}) "
                   "WHERE aum_post IS NOT NULL AND recorded_ts IS NOT NULL")
        db.execute("INSERT INTO meta (key, value) VALUES ('charges_in_cash', ?)", (_now(),))


def _now():
    # Microseconds keep a deposit and the run around it in the right order (the return calc compares them).
    # IST without the offset, like every earlier row, even if the server's clock is on UTC.
    return datetime.now(IST).replace(tzinfo=None).isoformat(timespec="microseconds")


class Ledger:
    def __init__(self, path=DB_FILE):
        Path(path).parent.mkdir(exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            _charges_in_cash(self.db)

    def _rows(self, sql, args=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def _write(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args).lastrowid

    def _journal(self, day, kind, amount, symbol=None, qty=None, price=None, run_id=None, note=None):
        self._write("INSERT INTO journal (ts, date, kind, symbol, qty, price, amount, run_id, note) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (_now(), str(day), kind, symbol, qty, price, round(amount, 2), run_id, note))

    # ---- reads ----

    def is_empty(self):
        return not self._rows("SELECT 1 FROM journal LIMIT 1")

    def cash(self):
        """Momentum cash in Kite that's in no stock: everything in, minus buys, withdrawals and Zerodha's charges."""
        return round(self._rows("SELECT COALESCE(SUM(amount), 0) AS c FROM journal")[0]["c"], 2)

    def positions(self):
        """Open momentum positions: symbol -> {qty, avg_price, entry_date}."""
        result = {}
        for row in self._rows("SELECT * FROM trades WHERE exit_date IS NULL ORDER BY entry_date, id"):
            position = result.setdefault(row["symbol"], {"qty": 0, "cost": 0.0, "entry_date": row["entry_date"]})
            position["qty"] += row["qty"]
            position["cost"] += row["qty"] * row["entry_price"]
        for position in result.values():
            position["avg_price"] = position.pop("cost") / position["qty"]
        return result

    def sell_pnl(self, symbol, qty, price):
        """Profit (or loss) a sale of qty at price would book: first-in first-out against the open lots,
        the same way record_sell closes them. Price move only, before charges."""
        pnl, remaining = 0.0, qty
        for lot in self._rows("SELECT qty, entry_price FROM trades WHERE symbol = ? AND exit_date IS NULL "
                              "ORDER BY entry_date, id", (symbol,)):
            sold = min(remaining, lot["qty"])
            pnl += sold * (price - lot["entry_price"])
            remaining -= sold
            if remaining <= 0:
                break
        return round(pnl, 2)

    def trades(self):
        return self._rows("SELECT * FROM trades ORDER BY entry_date, id")

    def journal(self):
        return self._rows("SELECT * FROM journal ORDER BY ts, id")

    def totals(self):
        rows = self._rows("SELECT kind, COALESCE(SUM(amount), 0) AS total FROM journal GROUP BY kind")
        return {row["kind"]: row["total"] for row in rows}

    def runs(self, limit=24):
        return self._rows("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))

    def executed_on(self, day):
        """A live rebalance (manual or scheduled) already went through on this day. Used only to stop the
        scheduled month-end run placing a second time on the same day; manual runs can place any day."""
        return bool(self._rows("SELECT 1 FROM runs WHERE asof = ? AND mode NOT IN ('paper', 'exit', 'topup') "
                               "AND status IN ('done', 'partial')", (str(day),)))

    def withdrawn_in_year(self, year):
        return bool(self._rows("SELECT 1 FROM journal WHERE kind = 'withdrawal' AND date LIKE ?", (f"{year}-%",)))

    def snapshots(self):
        """Executed live runs in order: AUM before and after each, for the time-weighted return."""
        return self._rows("SELECT asof, ts, recorded_ts, aum_pre, aum_post FROM runs WHERE mode NOT IN ('paper', 'exit', 'topup') "
                          "AND status IN ('done', 'partial') AND aum_post IS NOT NULL ORDER BY id")

    def order_history(self):
        """Every order from live runs, manual imports and Exit now sells, newest first."""
        orders = []
        for run in self._rows("SELECT id, asof, mode, fills FROM runs WHERE mode != 'paper' AND fills IS NOT NULL "
                              "ORDER BY id DESC"):
            for order in reversed(json.loads(run["fills"] or "[]")):
                orders.append({**order, "run_id": run["id"], "source": run["mode"],
                               "placed": order.get("placed") or run["asof"]})
        return orders

    def deposits_between(self, start_ts, end_ts):
        rows = self._rows("SELECT COALESCE(SUM(amount), 0) AS d FROM journal WHERE kind = 'deposit' "
                          "AND ts > ? AND ts <= ?", (start_ts, end_ts))
        return rows[0]["d"]

    # ---- writes ----

    def add_cash(self, amount, day, note="Funds added"):
        return self._write("INSERT INTO journal (ts, date, kind, amount, note) VALUES (?,?,?,?,?)",
                           (_now(), str(day), "deposit", round(amount, 2), note))

    def remove_deposit(self, journal_id):
        self._write("DELETE FROM journal WHERE id = ? AND kind = 'deposit'", (journal_id,))

    def add_stock(self, symbol, qty, price, day, note="Added from outside the bot"):
        """A stock bought outside the bot joins the book: counted as funds added in kind, so cash is unchanged."""
        value = qty * price
        self._journal(day, "deposit", value, symbol=symbol, qty=qty, price=price, note=note)
        self._journal(day, "buy", -value, symbol=symbol, qty=qty, price=price, note=note)
        self._write("INSERT INTO trades (symbol, qty, entry_date, entry_price, entry_charges, source) "
                    "VALUES (?,?,?,?,?,?)", (symbol, qty, str(day), price, 0.0, "manual"))

    def _record_charges(self, day, side, symbol, qty, price, charges, run_id):
        """A charges entry. charges None means Kite couldn't price it yet: kept as a pending 0 entry with the
        trade's qty and price, so fill_pending_charges() can price it later."""
        if charges is None:
            self._journal(day, "charges", 0, symbol=symbol, qty=qty, price=price, run_id=run_id,
                          note=PENDING_NOTE[side])
        elif charges:
            self._journal(day, "charges", -charges, symbol=symbol, qty=qty, price=price, run_id=run_id,
                          note=CHARGES_NOTE[side])

    def record_buy(self, symbol, qty, price, day, charges, run_id=None):
        self._journal(day, "buy", -qty * price, symbol=symbol, qty=qty, price=price, run_id=run_id)
        self._record_charges(day, "BUY", symbol, qty, price, charges, run_id)
        self._write("INSERT INTO trades (symbol, qty, entry_date, entry_price, entry_charges, source) "
                    "VALUES (?,?,?,?,?,?)", (symbol, qty, str(day), price, charges, "bot"))

    def record_sell(self, symbol, qty, price, day, charges, run_id=None, note=None):
        """Close lots first-in first-out. A lot sold in part is split into a closed row and an open row."""
        self._journal(day, "sell", qty * price, symbol=symbol, qty=qty, price=price, run_id=run_id, note=note)
        self._record_charges(day, "SELL", symbol, qty, price, charges, run_id)
        remaining = qty
        lots = self._rows("SELECT * FROM trades WHERE symbol = ? AND exit_date IS NULL ORDER BY entry_date, id",
                          (symbol,))
        for lot in lots:
            if remaining <= 0:
                break
            sold = min(remaining, lot["qty"])
            share = None if charges is None else charges * sold / qty
            if sold == lot["qty"]:
                self._write("UPDATE trades SET exit_date = ?, exit_price = ?, exit_charges = ? WHERE id = ?",
                            (str(day), price, share, lot["id"]))
            else:
                entry_share = None if lot["entry_charges"] is None else lot["entry_charges"] * sold / lot["qty"]
                self._write("UPDATE trades SET qty = ?, entry_charges = ? WHERE id = ?",
                            (lot["qty"] - sold, None if entry_share is None else lot["entry_charges"] - entry_share,
                             lot["id"]))
                self._write("INSERT INTO trades (symbol, qty, entry_date, entry_price, entry_charges, exit_date, "
                            "exit_price, exit_charges, source) VALUES (?,?,?,?,?,?,?,?,?)",
                            (symbol, sold, lot["entry_date"], lot["entry_price"], entry_share, str(day), price,
                             share, lot["source"]))
            remaining -= sold

    def pending_charges(self):
        return self._rows("SELECT * FROM journal WHERE kind = 'charges' AND note IN (?, ?) ORDER BY id",
                          tuple(PENDING_NOTE.values()))

    def fill_pending_charges(self, price_charges):
        """Price charges that Kite couldn't price when the trade happened.

        price_charges(trades) gets [{symbol, side, qty, price}] for one side and returns a charge (or None) each.
        Returns how many were filled in."""
        filled = 0
        for side in ("BUY", "SELL"):
            rows = [r for r in self.pending_charges() if r["note"] == PENDING_NOTE[side]]
            charges = price_charges([{"symbol": r["symbol"], "side": side, "qty": r["qty"], "price": r["price"]}
                                     for r in rows]) if rows else []
            for row, charge in zip(rows, charges):
                if charge is None:
                    continue
                self._write("UPDATE journal SET amount = ?, note = ? WHERE id = ?",
                            (round(-charge, 2), CHARGES_NOTE[side], row["id"]))
                date_column, charges_column = ("entry_date", "entry_charges") if side == "BUY" \
                    else ("exit_date", "exit_charges")
                lots = self._rows(f"SELECT id, qty FROM trades WHERE symbol = ? AND {date_column} = ? "
                                  f"AND {charges_column} IS NULL", (row["symbol"], row["date"]))
                for lot in lots:
                    self._write(f"UPDATE trades SET {charges_column} = ? WHERE id = ?",
                                (charge * lot["qty"] / row["qty"], lot["id"]))
                filled += 1
        return filled

    def record_withdrawal(self, amount, day, run_id=None):
        self._journal(day, "withdrawal", -amount, run_id=run_id,
                      note="Annual withdrawal: move this amount out of Kite yourself")

    def start_run(self, month, asof, mode, plan, aum_pre, withdrawal):
        return self._write("INSERT INTO runs (month, asof, ts, mode, status, plan, aum_pre, withdrawal) "
                           "VALUES (?,?,?,?,?,?,?,?)",
                           (month, str(asof), _now(), mode, "planned", json.dumps(plan, default=str), aum_pre,
                            withdrawal))

    def finish_run(self, run_id, status, fills=None, aum_post=None):
        self._write("UPDATE runs SET status = ?, fills = ?, aum_post = ?, recorded_ts = ? WHERE id = ?",
                    (status, json.dumps(fills or [], default=str), aum_post, _now(), run_id))
