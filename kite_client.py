"""Zerodha Kite API calls: holdings, live prices, daily candles, orders, margins.

The daily token comes from the shared file the 5-Min-Reversal page writes (see login.py). Every API call and
its response goes to logs/api.log, which starts afresh each day (old days kept 90 days).
"""
import json
import logging
import re
import socket
import threading
import time
from datetime import date, datetime, timedelta, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import pandas as pd
from kiteconnect import KiteConnect
from kiteconnect.exceptions import NetworkException, TokenException

import login

BASE_DIR = Path(__file__).resolve().parent
IST = timezone(timedelta(hours=5, minutes=30))
HISTORICAL_GAP_SECONDS = 0.35  # Kite allows 3 historical requests a second
RETRIES = 3
RETRY_SECONDS = 2
FAILED_TOKEN_RECHECK_SECONDS = 30  # don't hit Kite on every page refresh with a token that just failed
ORDER_TAG = "MOM20"  # marks this bot's orders in the Kite order book
MARKET_PROTECTION = -1  # Kite refuses API market orders without it; -1 = Kite's automatic protection band
ORDER_GAP_SECONDS = 0.25  # Kite allows 10 orders a second; 4 a second leaves room for the other bots
ETF_SUFFIXES = ("BEES", "ETF", "IETF", "CASE")

(BASE_DIR / "logs").mkdir(exist_ok=True)
api_log = logging.getLogger("kite_api")
api_log.setLevel(logging.INFO)
api_log.propagate = False
# A new api.log each midnight; the old one becomes api.log.YYYY-MM-DD and is kept for 90 days.
_handler = TimedRotatingFileHandler(BASE_DIR / "logs" / "api.log", when="midnight", backupCount=90,
                                    encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
api_log.addHandler(_handler)

# Kite whitelists one IPv4 address, but a server with IPv6 (AWS gives one) sends requests over IPv6 by
# default, and Kite refuses those orders (it happened to 5-Min-Reversal on 2026-11-09). So every connection
# this process opens looks up IPv4 addresses only, leaving the whitelisted address as the only way out.
_system_getaddrinfo = socket.getaddrinfo


def _ipv4_only_getaddrinfo(host, port, family=0, *args, **kwargs):
    if family == socket.AF_UNSPEC:
        family = socket.AF_INET
    return _system_getaddrinfo(host, port, family, *args, **kwargs)


socket.getaddrinfo = _ipv4_only_getaddrinfo


def _short(value):
    text = json.dumps(value, default=str)
    return text if len(text) <= 2000 else f"{text[:2000]}... ({len(text)} chars)"


class KiteClient:
    def __init__(self, env_file, token_file):
        env_file = (BASE_DIR / env_file).resolve()
        self.token_file = (BASE_DIR / Path(token_file).expanduser()).resolve()  # an absolute path stays as is
        self.api_key = login.env_value(env_file, "KITE_API_KEY")
        self.api_secret = login.env_value(env_file, "KITE_API_SECRET")
        self.kite = KiteConnect(api_key=self.api_key) if self.configured() else None
        self.user = None
        self._verified_token = None
        self._failed_token = None
        self._failed_at = 0
        self._last_historical = 0
        self._historical_lock = threading.Lock()
        self._last_order = 0
        self._order_lock = threading.Lock()
        self._instruments = None
        self._instruments_day = None

    def configured(self):
        return bool(self.api_key and self.api_secret) and "your_" not in self.api_key + self.api_secret

    # ---- login state (the login itself is in login.py) ----

    def logged_in(self):
        """True when today's token works. Re-reads the shared file each time: the other bot may have logged in."""
        if not self.configured():
            return False
        token = login.load_token(self.token_file)
        if not token:
            return False
        if token == self._verified_token:
            return True
        if token == self._failed_token and time.time() - self._failed_at < FAILED_TOKEN_RECHECK_SECONDS:
            return False
        self.kite.set_access_token(token)
        try:
            profile = self.call("profile", retry=False)
        except Exception:
            self._failed_token, self._failed_at = token, time.time()
            return False
        self.user = f"{profile.get('user_name')} ({profile.get('user_id')})"
        self._verified_token = token
        return True

    # ---- API calls ----

    def call(self, name, *args, retry=True, **kwargs):
        """Call a KiteConnect method, logging the request and response. Retries reads, never orders."""
        tries = RETRIES if retry else 1
        for attempt in range(1, tries + 1):
            api_log.info(f"-> {name} {_short([args, kwargs]) if name != 'generate_session' else ''}")
            try:
                result = getattr(self.kite, name)(*args, **kwargs)
            except TokenException as error:
                self._verified_token = None
                api_log.info(f"<- {name} TOKEN ERROR {error!r}")
                raise
            except Exception as error:
                api_log.info(f"<- {name} ERROR {error!r}")
                retryable = isinstance(error, NetworkException) or "Too many requests" in str(error)
                if attempt == tries or not retryable:
                    raise
                time.sleep(RETRY_SECONDS * attempt)
                continue
            if name == "generate_session":
                api_log.info(f"<- {name} ok")
            elif name in ("instruments", "historical_data"):
                api_log.info(f"<- {name} {len(result)} rows")
            else:
                api_log.info(f"<- {name} {_short(result)}")
            return result

    def holdings(self):
        """Kite delivery holdings: symbol -> quantity, including T1 shares not yet settled."""
        holdings = {}
        for row in self.call("holdings"):
            symbol = row["tradingsymbol"].removesuffix("-BE")
            quantity = row.get("quantity", 0) + row.get("t1_quantity", 0)
            holdings[symbol] = holdings.get(symbol, 0) + quantity
        return holdings

    def holdings_detail(self):
        """Kite's own view of each holding, today's CNC buys included: symbol -> {qty, avg_price, price}. The
        price is what the Kite app shows: live in market hours, the official close after 15:30."""
        detail = {}
        for row in self.call("holdings"):
            symbol = row["tradingsymbol"].removesuffix("-BE")
            entry = detail.setdefault(symbol, {"qty": 0, "cost": 0.0, "price": row.get("last_price")})
            qty = row.get("quantity", 0) + row.get("t1_quantity", 0)
            entry["qty"] += qty
            entry["cost"] += qty * (row.get("average_price") or 0)
        # Shares bought today sit in Kite's day positions, not holdings, until the next morning.
        for row in self.call("positions")["day"]:
            if row.get("product") != "CNC" or row.get("exchange") != "NSE" or (row.get("quantity") or 0) <= 0:
                continue
            symbol = row["tradingsymbol"].removesuffix("-BE")
            entry = detail.setdefault(symbol, {"qty": 0, "cost": 0.0, "price": row.get("last_price")})
            entry["qty"] += row["quantity"]
            entry["cost"] += row["quantity"] * (row.get("average_price") or 0)
        for entry in detail.values():
            entry["avg_price"] = entry.pop("cost") / entry["qty"] if entry["qty"] else None
        return detail

    def trade_charges(self, trades):
        """Zerodha's exact charges for each trade at today's rates (STT, exchange, SEBI, stamp duty, GST,
        brokerage), from Kite's virtual contract note. trades: [{symbol, side, qty, price}]. Calculation only."""
        params = [{"order_id": str(i), "exchange": "NSE", "tradingsymbol": self.tradingsymbol(t["symbol"]),
                   "transaction_type": t["side"], "variety": "regular", "product": "CNC", "order_type": "MARKET",
                   "quantity": int(t["qty"]), "average_price": float(t["price"])} for i, t in enumerate(trades)]
        if not params:
            return []
        return [row["charges"]["total"] for row in self.call("get_virtual_contract_note", params)]

    def bot_orders_today(self):
        """Today's orders placed by this bot (tagged MOM20), as Kite reports them. Kite only returns today's."""
        return [{"order_id": o["order_id"], "symbol": o["tradingsymbol"].removesuffix("-BE"),
                 "side": o["transaction_type"], "qty": o.get("quantity") or 0, "filled": o.get("filled_quantity") or 0,
                 "average_price": o.get("average_price") or 0, "status": o.get("status"),
                 "time": str(o.get("order_timestamp") or "")}
                for o in self.call("orders") if o.get("tag") == ORDER_TAG]

    def ltp(self, symbols):
        """Last traded price for each NSE symbol (plain symbols, whatever series they trade in)."""
        prices = {}
        names = {self.tradingsymbol(symbol): symbol for symbol in symbols}
        keys = list(names)
        for start in range(0, len(keys), 500):
            batch = [f"NSE:{name}" for name in keys[start:start + 500]]
            for key, quote in self.call("ltp", batch).items():
                prices[names[key.split(":", 1)[1]]] = quote["last_price"]
        return prices

    def instruments(self):
        """NSE stocks, refreshed once a day: symbol -> {token, name, tradingsymbol}.

        A stock moved to the trade-for-trade BE series trades as e.g. 'HFCL-BE'; it's listed under its
        plain symbol, which is the name the ledger and the index use. REITs (-RR) and InvITs (-IV) aren't stocks.
        """
        today = now_ist().date()
        if self._instruments is None or self._instruments_day != today:
            rows = self.call("instruments", "NSE")
            result = {}
            for row in rows:
                if row.get("segment") != "NSE" or row.get("instrument_type") != "EQ":
                    continue
                symbol = row["tradingsymbol"]
                if symbol.endswith("-BE"):
                    symbol = symbol[:-3]
                    if symbol in result:
                        continue
                elif re.search(r"-[A-Z0-9]{2}$", symbol):
                    continue  # another series: REIT, InvIT, SME, ... ('NAM-INDIA' is a plain stock)
                result[symbol] = {"token": row["instrument_token"], "name": row.get("name") or "",
                                  "tradingsymbol": row["tradingsymbol"]}
            self._instruments = result
            self._instruments_day = today
        return self._instruments

    def tradingsymbol(self, symbol):
        return self.instruments().get(symbol, {}).get("tradingsymbol", symbol)

    def is_etf(self, symbol):
        name = (self._instruments or {}).get(symbol, {}).get("name", "").upper()
        return symbol.upper().endswith(ETF_SUFFIXES) or " ETF" in f" {name}" or "BEES" in name

    def daily_candles(self, symbol, start, end):
        """Daily candles from start to end (dates), indexed by date, with close and volume."""
        token = self.instruments()[symbol]["token"]
        with self._historical_lock:
            wait = self._last_historical + HISTORICAL_GAP_SECONDS - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last_historical = time.time()
            rows = self.call("historical_data", token, start, end, "day")
        if not rows:
            return pd.DataFrame(columns=["close", "volume"], index=pd.DatetimeIndex([]))
        frame = pd.DataFrame(rows)
        frame.index = pd.DatetimeIndex([pd.Timestamp(d.date() if hasattr(d, "date") else d) for d in frame.pop("date")])
        return frame[["close", "volume"]]

    def available_cash(self):
        """Kite equity margin available right now (shared with every other strategy in the account)."""
        return self.call("margins", "equity")["available"]["live_balance"]

    def place_market_order(self, symbol, side, quantity):
        # Spaced out: Kite allows 10 orders a second, and the account is shared with the other bots.
        with self._order_lock:
            wait = self._last_order + ORDER_GAP_SECONDS - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last_order = time.time()
            return self.call(
                "place_order", variety="regular", exchange="NSE", tradingsymbol=self.tradingsymbol(symbol),
                transaction_type=side, quantity=int(quantity), product="CNC", order_type="MARKET",
                market_protection=MARKET_PROTECTION, tag=ORDER_TAG, retry=False,
            )

    def order_status(self, order_id):
        """Latest state of an order: status, filled quantity, average price, Kite's message."""
        last = self.call("order_history", order_id)[-1]
        return {
            "status": last["status"],
            "filled": last.get("filled_quantity") or 0,
            "average_price": last.get("average_price") or 0,
            "message": last.get("status_message") or "",
        }

    def cancel_order(self, order_id):
        return self.call("cancel_order", variety="regular", order_id=order_id, retry=False)


def now_ist():
    return datetime.now(IST)
