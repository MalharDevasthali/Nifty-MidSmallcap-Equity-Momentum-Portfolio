"""Index constituents from niftyindices.com and the NSE trading calendar.

Both are cached in data/, so a site that's down falls back to the last good copy.
"""
import csv
import html
import http.cookiejar
import io
import json
import math
import re
import urllib.request
from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONSTITUENTS_URL = "https://www.niftyindices.com/IndexConstituent/ind_{slug}list.csv"
NSE_HOME = "https://www.nseindia.com/"
HOLIDAYS_URL = "https://www.nseindia.com/api/holiday-master?type=trading"
HOLIDAYS_FILE = DATA_DIR / "nse_holidays.json"
HOLIDAYS_MAX_AGE_DAYS = 7
CHARGES_URL = "https://zerodha.com/charges/"
CHARGE_RATES_FILE = DATA_DIR / "charge_rates.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}


def _slug(index_name):
    return index_name.lower().replace(" ", "")


def constituents(index_name, log=print):
    """Current symbols of the index (e.g. 'Nifty MidSmallcap 400'). Downloads a fresh list each run."""
    DATA_DIR.mkdir(exist_ok=True)
    slug = _slug(index_name)
    cache = DATA_DIR / f"universe_{slug}.csv"
    try:
        request = urllib.request.Request(CONSTITUENTS_URL.format(slug=slug), headers=HEADERS)
        with urllib.request.urlopen(request, timeout=20) as response:
            text = response.read().decode("utf-8-sig")
        if "Symbol" not in text.splitlines()[0]:
            raise ValueError("unexpected file format")
        cache.write_text(text, encoding="utf-8")
    except Exception as error:
        if not cache.exists():
            raise RuntimeError(f"Couldn't download the {index_name} list ({error}) and there's no saved copy.")
        saved = datetime.fromtimestamp(cache.stat().st_mtime)
        log(f"Couldn't download the {index_name} list ({error}). Using the copy saved {saved:%d %b %Y}.")
        text = cache.read_text(encoding="utf-8")
    rows = csv.DictReader(io.StringIO(text))
    return [row["Symbol"].strip() for row in rows if row.get("Symbol", "").strip()]


def _download_holidays():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = list(HEADERS.items())
    opener.open(NSE_HOME, timeout=20).read()  # NSE's API needs the cookies its home page sets
    with opener.open(HOLIDAYS_URL, timeout=20) as response:
        payload = json.loads(response.read().decode())
    days = [datetime.strptime(row["tradingDate"], "%d-%b-%Y").date().isoformat() for row in payload.get("CM", [])]
    if not days:
        raise ValueError("empty holiday list")
    return days


def holidays(extra=(), log=print):
    """NSE equity trading holidays, plus any dates listed under 'holidays' in config.yaml."""
    DATA_DIR.mkdir(exist_ok=True)
    cached = {}
    if HOLIDAYS_FILE.exists():
        cached = json.loads(HOLIDAYS_FILE.read_text())
    fetched = cached.get("fetched")
    stale = not fetched or date.fromisoformat(fetched) < date.today() - timedelta(days=HOLIDAYS_MAX_AGE_DAYS)
    if stale:
        try:
            days = sorted(set(cached.get("days", [])) | set(_download_holidays()))
            cached = {"fetched": date.today().isoformat(), "days": days}
            HOLIDAYS_FILE.write_text(json.dumps(cached, indent=1))
        except Exception as error:
            log(f"Couldn't download NSE holidays ({error}). Using saved list and config holidays.")
    return {date.fromisoformat(day) for day in cached.get("days", [])} | {date.fromisoformat(str(d)) for d in extra}


def _equity_delivery_cell(page, row_name):
    """The equity delivery column of a row in zerodha.com's equity charges table (its first table)."""
    match = re.search(rf'<td class="charges-heads">\s*{re.escape(row_name)}\s*</td>\s*<td>(.*?)</td>', page, re.S)
    if not match:
        raise ValueError(f"'{row_name}' not found")
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", match.group(1)))).strip()


def _percent(text, label=""):
    match = re.search(rf"{label}\s*([\d.]+)\s*%", text)
    if not match:
        raise ValueError(f"no % in '{text}'")
    return float(match.group(1)) / 100


def _read_charges_page():
    """Equity delivery rates and the DP charge, as published on zerodha.com/charges."""
    request = urllib.request.Request(CHARGES_URL, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=20) as response:
        page = response.read().decode("utf-8", "ignore")
    brokerage = _equity_delivery_cell(page, "Brokerage")
    if "zero" not in brokerage.lower():
        raise ValueError(f"delivery brokerage is no longer zero: '{brokerage}'")
    stt = _equity_delivery_cell(page, "STT/CTT")
    if "buy" not in stt or "sell" not in stt:
        raise ValueError(f"unexpected STT wording: '{stt}'")
    gst = _equity_delivery_cell(page, "GST")
    sebi = re.search(r"([\d.]+)\s*/\s*crore", _equity_delivery_cell(page, "SEBI charges"))
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    dp = re.search(r"DP \(Depository participant\) charges\s*₹\s*([\d.]+)\s*per scrip", text)
    if not sebi or not dp:
        raise ValueError("SEBI or DP charge not found")
    rates = {"stt": _percent(stt), "exchange": _percent(_equity_delivery_cell(page, "Transaction charges"), "NSE:"),
             "gst": _percent(gst), "sebi_per_crore": float(sebi.group(1)),
             "stamp_buy": _percent(_equity_delivery_cell(page, "Stamp charges")), "dp": float(dp.group(1))}
    if not (0 < rates["stt"] < 0.01 and 0 < rates["exchange"] < 0.001 and 0 < rates["gst"] < 0.5
            and 0 < rates["stamp_buy"] < 0.01 and 1 <= rates["dp"] <= 100):
        raise ValueError(f"rates look wrong: {rates}")
    return rates


def charge_rates(log=print):
    """zerodha.com/charges' published equity delivery rates (STT, exchange, SEBI, stamp duty, GST) and DP
    charge, read once a day; the last good read if the page can't be read now; None if never read."""
    DATA_DIR.mkdir(exist_ok=True)
    cached = json.loads(CHARGE_RATES_FILE.read_text()) if CHARGE_RATES_FILE.exists() else {}
    if cached.get("fetched") == date.today().isoformat():
        return cached["rates"]
    try:
        rates = _read_charges_page()
    except Exception as error:
        log(f"Couldn't read charges from zerodha.com ({error}).")
        return cached.get("rates")
    if rates != cached.get("rates"):
        log(f"Published delivery charges (zerodha.com): STT {rates['stt']:.3%} each side, NSE "
            f"{rates['exchange']:.5%}, SEBI ₹{rates['sebi_per_crore']:g}/crore, stamp {rates['stamp_buy']:.3%} on "
            f"buys, GST {rates['gst']:.0%}, DP ₹{rates['dp']:.2f} per stock sold.")
    CHARGE_RATES_FILE.write_text(json.dumps({"fetched": date.today().isoformat(), "rates": rates}))
    return rates


def charges_from_rates(trade, rates):
    """A trade's charges ({side, qty, price}) from the published rates, excluding DP. Stamp duty is rounded to
    the rupee, as Kite's contract note does."""
    value = trade["qty"] * trade["price"]
    exchange = value * rates["exchange"]
    sebi = value * rates["sebi_per_crore"] / 1e7
    stamp = math.floor(value * rates["stamp_buy"] + 0.5) if trade["side"] == "BUY" else 0
    return value * rates["stt"] + exchange + sebi + stamp + (exchange + sebi) * rates["gst"]


def dp_charge(fallback, log=print):
    """Zerodha's DP charge per stock sold (GST included), from zerodha.com/charges. It isn't in Kite's
    contract note. The dp_charge_per_sell setting is used only if the page has never been read."""
    rates = charge_rates(log)
    return rates["dp"] if rates else fallback


def is_trading_day(day, holiday_set):
    return day.weekday() < 5 and day not in holiday_set


def last_trading_day(year, month, holiday_set):
    day = date(year, month, monthrange(year, month)[1])
    while not is_trading_day(day, holiday_set):
        day -= timedelta(days=1)
    return day


def next_month_end_run(now, scan_time, holiday_set):
    """Datetime (naive, IST) of the next scheduled month-end scan at or after now."""
    hour, minute = map(int, scan_time.split(":"))
    year, month = now.year, now.month
    for _ in range(3):
        run = datetime.combine(last_trading_day(year, month, holiday_set), datetime.min.time()).replace(
            hour=hour, minute=minute)
        if run >= now.replace(tzinfo=None):
            return run
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return None
