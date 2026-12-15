"""Rebuild the members of the Nifty MidSmallcap 400 and Nifty 100 on every date since April 2016.

NSE publishes only today's member lists. Every change since is announced in a press release on
niftyindices.com (semi-annual reviews, and one-off replacements for mergers, delistings and suspensions).
This script:

1. downloads the press release list and every equity index-change PDF (cached in data/press_releases/);
2. parses each PDF into events: (effective date, index, "in" / "out", symbol);
3. starts from today's official member lists and undoes the events backwards in time.

Outputs (in data/):
  index_events.csv   every parsed change, with the press release it came from
  membership.csv     one row per (index, symbol, from, to): when each stock was a member

Run:  python pipeline/index_history.py
"""
import csv
import json
import logging
import re
import time
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import pdfplumber

logging.disable(logging.WARNING)  # pdfplumber is noisy about fonts

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
PDF_DIR = DATA / "press_releases"
SITE = "https://www.niftyindices.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
START = date(2016, 1, 1)

# Index name in a press release section header -> our key. Exact names only: "Nifty 100" must not match
# "Nifty100 Low Volatility 30" or "Nifty 100 Equal Weight".
# The Nifty 100 is the Nifty 50 plus the Nifty Next 50; releases announce its changes under those two.
INDEX_KEYS = {
    "niftymidsmallcap400": "MSC400",
    "nifty50": "N50",
    "niftynext50": "NN50",
}
CURRENT_LISTS = {
    "MSC400": f"{SITE}/IndexConstituent/ind_niftymidsmallcap400list.csv",
    "N50": f"{SITE}/IndexConstituent/ind_nifty50list.csv",
    "NN50": f"{SITE}/IndexConstituent/ind_niftynext50list.csv",
}
SKIP_TITLES = re.compile(r"fixed income|fpi|g-sec|gsec|bond|sdl|debt|t-bill|money market|launch|etf|arbitration|"
                         r"minutes|conference|forex|reference rate|ipo index|sme emerge|recognized|calendar|aum|"
                         r"webinar|discontinu")
KEEP_TITLES = re.compile(r"change|replacement|exclusion|inclusion|revision|review|reconstitution|maintenance|structure")
MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
DATE_TEXT = rf"({MONTHS})\s*(\d{{1,2}})\s*,?\s*(\d{{4}})"
# Reviews announced and then called off. The semi-annual review due on 27 March 2020 was postponed because of
# COVID (press release of 13 May 2020) and replaced by a new review effective 26 June 2020.
CANCELLED_EFFECTIVE_DATES = {date(2020, 3, 27)}
# Changes announced in a table layout the parser doesn't read: revocations of announced changes.
REVOKED = {  # (effective, index, action, symbol)
    (date(2024, 3, 28), "MSC400", "in", "IREDA"),    # release of 19 Mar 2024: inclusion revoked
    (date(2024, 3, 28), "MSC400", "out", "VGUARD"),  # release of 19 Mar 2024: exclusion revoked
    (date(2024, 9, 30), "MSC400", "out", "IDEA"),    # release of 25 Sep 2024: exclusion revoked
}
ADDED = [  # (effective, index, action, symbol, source)
    (date(2024, 9, 30), "MSC400", "out", "PRSMJOHNSN", "ind_prs25092024.pdf"),  # excluded in place of IDEA
]
# Renames missing from NSE's symbolchange.csv: old -> new (applied at any date).
EXTRA_RENAMES = {"BURGERKING": "RBA", "PHILIPCARB": "PCBL"}
SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{1,19}$")


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(request, timeout=60).read()


def press_releases():
    """[(published date, pdf path, title)] for equity index changes since START, downloading new PDFs."""
    page = DATA / "press_release_page.html"
    if not page.exists():
        page.write_bytes(fetch(f"{SITE}/press-release"))
    html = page.read_text(encoding="utf-8", errors="ignore")
    found = re.findall(r'data-date="([^"]+)"[^>]*>\s*<p>[^<]*</p>\s*<a href=\'([^\']+)\'[^>]*>([^<]+)</a>', html)
    releases = {}
    for published, href, title in found:
        try:
            day = datetime.strptime(published.strip(), "%b %d, %Y").date()
        except ValueError:
            continue
        lowered = " ".join(title.lower().split())
        if day < START or SKIP_TITLES.search(lowered) or not KEEP_TITLES.search(lowered):
            continue
        releases[href.strip()] = (day, PDF_DIR / href.strip().split("/")[-1], " ".join(title.split()))
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    for href, (_, path, _) in releases.items():
        if not path.exists():
            path.write_bytes(fetch(SITE + href))
            time.sleep(0.3)
    return sorted(releases.values())


def pdf_lines(path):
    cache = path.with_suffix(".txt")
    if not cache.exists():
        try:
            with pdfplumber.open(path) as pdf:
                cache.write_text("\n".join(page.extract_text() or "" for page in pdf.pages), encoding="utf-8")
        except Exception as error:  # a few links on the site serve an HTML error page instead of a PDF
            print(f"  skipped {path.name}: {error}")
            cache.write_text("", encoding="utf-8")
    return [" ".join(line.split()) for line in cache.read_text(encoding="utf-8").splitlines()]


def parse_date(match):
    month, day, year = match
    return datetime.strptime(f"{month} {day} {year}", "%B %d %Y").date()


def parse_release(published, path):
    """Events in one press release: [(effective, index, action, symbol)]."""
    lines = pdf_lines(path)
    text = " ".join(lines).lower()
    effective_dates = [parse_date(m) for m in re.findall(rf"(?:effective|w\.?e\.?f\.?)\D{{0,40}}?{DATE_TEXT}", text)]
    default_effective = next((d for d in effective_dates if d >= published), published)

    events, index, action, effective = [], None, None, default_effective
    for i, line in enumerate(lines):
        lowered = line.lower()
        for found in re.findall(rf"(?:effective|w\.?e\.?f\.?)\D{{0,40}}?{DATE_TEXT}", lowered):
            if parse_date(found) >= published:
                effective = parse_date(found)
        header = re.match(r"^\(?(?:\d{1,2}|[a-z]{1,2})[\).]\s*(.+)$", line)  # "6) NIFTY ..." or "m) Nifty ..."
        if header and not re.match(r"^\d+\s+\S+.*\s[A-Z0-9&\-]{2,}$", line):
            name = re.sub(r"[^a-z0-9]", "", header.group(1).lower().replace("index", ""))
            index, action = INDEX_KEYS.get(name), None
            continue
        if "being excluded" in lowered or "are excluded" in lowered:
            action = "out"
            continue
        if "being included" in lowered or "are included" in lowered:
            action = "in"
            continue
        if index is None or action is None:
            continue
        row = re.match(r"^(\d{1,3})\s+(.*)$", line)
        if not row:
            continue
        words = row.group(2).split()
        symbol = words[-1] if words else ""
        if not SYMBOL.match(symbol) and i + 1 < len(lines) and SYMBOL.match(lines[i + 1].split()[-1] if lines[i + 1] else ""):
            symbol = lines[i + 1].split()[-1]  # a long company name wrapped onto the next line
        if SYMBOL.match(symbol) and not symbol.isdigit():
            events.append((effective, index, action, symbol))
    return events


def symbol_changes():
    """old symbol -> [(effective date, new symbol)], from NSE's symbolchange.csv."""
    path = DATA / "symbolchange.csv"
    if not path.exists():
        path.write_bytes(fetch("https://nsearchives.nseindia.com/content/equities/symbolchange.csv"))
    changes = defaultdict(list)
    with path.open(encoding="utf-8", errors="ignore") as f:
        for row in csv.reader(f):
            if len(row) < 4 or row[1].strip() == "OLD SYMBOL":
                continue
            try:
                day = datetime.strptime(row[3].strip(), "%d-%b-%Y").date()
            except ValueError:
                continue
            changes[row[1].strip()].append((day, row[2].strip()))
    return {old: sorted(news) for old, news in changes.items()}


def latest_symbol(symbol, on_day, changes):
    """The symbol a stock traded under on on_day, followed through every later rename to today's."""
    for _ in range(10):
        if symbol in EXTRA_RENAMES:
            symbol = EXTRA_RENAMES[symbol]
            continue
        later = [(day, new) for day, new in changes.get(symbol, []) if day > on_day]
        if not later:
            return symbol
        on_day, symbol = later[0]
    return symbol


def all_events():
    """Every change, newest press release winning when two releases list the same change (a reschedule)."""
    latest, changes = {}, symbol_changes()
    for published, path, title in press_releases():
        for effective, index, action, symbol in parse_release(published, path):
            if effective in CANCELLED_EFFECTIVE_DATES:
                continue
            symbol = latest_symbol(symbol, effective - timedelta(days=1), changes)
            # A reschedule repeats a change within weeks with a new date: key on the change and its half-year.
            key = (index, action, symbol, effective.year, (effective.month - 1) // 6)
            latest[key] = {"effective": effective, "index": index, "action": action, "symbol": symbol,
                           "published": published, "source": path.name, "title": title}
    for effective, index, action, symbol, source in ADDED:
        latest[(index, action, symbol, effective.year, (effective.month - 1) // 6)] = {
            "effective": effective, "index": index, "action": action, "symbol": symbol,
            "published": effective, "source": source, "title": "added by hand (table layout)"}
    events = [e for e in latest.values() if (e["effective"], e["index"], e["action"], e["symbol"]) not in REVOKED]
    events.sort(key=lambda e: (e["effective"], e["index"], e["action"], e["symbol"]))
    return events


def current_members(index):
    path = DATA / f"current_{index}.csv"
    if not path.exists():
        path.write_bytes(fetch(CURRENT_LISTS[index]))
    with path.open(encoding="utf-8-sig") as f:
        return {row["Symbol"].strip() for row in csv.DictReader(f)}, date.fromtimestamp(path.stat().st_mtime)


def membership(events, index):
    """Walk back from today's list. Returns [(symbol, from, to)], to = None while still a member."""
    members, as_of = current_members(index)
    spans, end = [], {symbol: None for symbol in members}
    problems = []
    for event in sorted((e for e in events if e["index"] == index and e["effective"] <= as_of),
                        key=lambda e: e["effective"], reverse=True):
        symbol, day = event["symbol"], event["effective"]
        if event["action"] == "in":  # undo an inclusion: before this day the stock wasn't a member
            if symbol in end:
                spans.append((symbol, day, end.pop(symbol)))
            else:
                problems.append(f"{day} {index}: {symbol} included, but not a member after that")
        else:  # undo an exclusion: before this day it was a member
            if symbol in end:
                problems.append(f"{day} {index}: {symbol} excluded, but still a member after that")
            end[symbol] = day - timedelta(days=1)
    first = date(2016, 4, 1) if index == "MSC400" else START
    spans += [(symbol, first, last) for symbol, last in end.items()]
    return sorted(spans), problems


def main():
    events = all_events()
    with (DATA / "index_events.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(events[0]))
        writer.writeheader()
        writer.writerows(events)
    rows = []
    for index in ("MSC400", "N50", "NN50"):
        spans, problems = membership(events, index)
        rows += [{"index": index, "symbol": s, "from": a, "to": b or ""} for s, a, b in spans]
        print(f"{index}: {sum(e['index'] == index for e in events)} events, {len(spans)} membership spans, "
              f"{len(problems)} problems")
        for line in problems[:30]:
            print("  " + line)
    with (DATA / "membership.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["index", "symbol", "from", "to"])
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
