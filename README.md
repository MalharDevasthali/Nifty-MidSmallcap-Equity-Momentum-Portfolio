# Nifty MidSmallcap Equity Momentum Portfolio

**Momentum 20**: a monthly, rules-based momentum portfolio on NSE mid and small caps.

A rules-based stock portfolio that I designed, backtested across 9 parameter sets on 10 years of NSE data,
and run live on Zerodha Kite. Once a month it ranks the Nifty MidSmallcap 400 by past return, keeps the
strongest 20 stocks and replaces the ones that have weakened.

> **Not investment advice.** This is a personal engineering project. Backtests don't predict future
> returns, and small-cap momentum can fall hard (see 2018 and 2025 below).

![CAGR of 9 models](results/cagr_by_model.png)

## Results (backtest, 31 Jan 2017 to 30 Oct 2026)

₹1 lakh invested at the start, 20 stocks, rebalanced on the last trading day of every month, after a 0.25%
cost on every buy and sell. Benchmark: the Nifty MidSmallcap 400 index, **14.9% CAGR** (₹1 lakh → ₹3.88 lakh).

**Two parameters were tested, 3 values each:**
- **Ranking lookback:** rank stocks by their 3-, 6- or 12-month return.
- **Exit rank:** sell a holding once it falls below rank 20, 30 or 40. A wider band means fewer trades.

### CAGR of all nine models

| Ranking | Exit at rank 20 | Exit at rank 30 | Exit at rank 40 |
|---|---:|---:|---:|
| 3-month | 15.9% | 17.5% | 15.5% |
| 6-month | 24.5% | 26.9% | 28.2% ◻ first live setup |
| 12-month | 28.1% | **30.5% ★ best, live now** | 29.9% |

### ₹1 lakh became

| Ranking | Exit at rank 20 | Exit at rank 30 | Exit at rank 40 |
|---|---:|---:|---:|
| 3-month | ₹4.20 L | ₹4.82 L | ₹4.06 L |
| 6-month | ₹8.46 L | ₹10.18 L | ₹11.24 L |
| 12-month | ₹11.16 L | **₹13.42 L** | ₹12.80 L |

### Trades per year

| Ranking | Exit at rank 20 | Exit at rank 30 | Exit at rank 40 |
|---|---:|---:|---:|
| 3-month | 271 | 231 | 209 |
| 6-month | 205 | 152 | 127 |
| 12-month | 150 | **99** | 76 |

### With a ₹100 minimum share price filter

| Ranking | Exit at rank 20 | Exit at rank 30 | Exit at rank 40 |
|---|---:|---:|---:|
| 3-month | 17.7% | 20.2% | 20.1% |
| 6-month | 22.6% | 24.1% | 24.0% |
| 12-month | 25.9% | 28.0% | 25.9% |

![Growth of ₹1 lakh](results/growth.png)

### Year by year

2017 from February, 2026 to October. No price filter.

| Year | 3m · 20 | 3m · 30 | 3m · 40 | 6m · 20 | 6m · 30 | 6m · 40 | 12m · 20 | 12m · 30 ★ | 12m · 40 | Index |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2017 | 62.2% | 63.3% | 50.1% | 69.9% | 86.9% | 89.9% | 87.2% | 93.6% | 91.5% | 44.8% |
| 2018 | −16.7% | −16.3% | −16.2% | −19.1% | −22.5% | −17.2% | −26.0% | −30.0% | −30.1% | −18.0% |
| 2019 | −8.4% | −2.2% | −4.4% | −0.8% | 8.0% | 15.5% | 9.5% | 8.4% | 15.2% | −2.9% |
| 2020 | −3.1% | 11.9% | 12.3% | 100.6% | 99.2% | 101.7% | 60.2% | 75.0% | 78.3% | 24.6% |
| 2021 | 87.0% | 69.2% | 77.2% | 82.4% | 85.0% | 85.4% | 120.5% | 124.4% | 101.9% | 51.3% |
| 2022 | 14.9% | 10.9% | 6.4% | −8.0% | −4.7% | −0.5% | −6.2% | −7.9% | −8.2% | 0.9% |
| 2023 | 43.5% | 49.5% | 49.9% | 60.4% | 63.2% | 59.6% | 51.2% | 60.7% | 68.1% | 45.3% |
| 2024 | 25.9% | 25.2% | 23.7% | 36.0% | 32.5% | 22.9% | 44.1% | 35.5% | 41.3% | 24.7% |
| 2025 | −18.5% | −19.3% | −24.7% | −19.0% | −18.6% | −19.7% | −13.9% | −9.6% | −13.1% | 1.2% |
| 2026 | 10.6% | 13.9% | 14.3% | 4.2% | 5.2% | 5.6% | 18.5% | 28.2% | 21.8% | −3.5% |

### What I learned from the grid, and what I changed

- **Longer lookbacks win.** 3-month momentum barely beats the index (15–18%) and trades 200+ times a year.
  6- and 12-month rankings roughly double the index's CAGR. Short-term moves are mostly noise.
- **A wider exit band helps, up to a point.** Holding a stock until it drops below rank 30 or 40, instead of
  20, cuts trading by a third to a half and lets winners run. Rank 30 was the sweet spot for 12 months.
- **I went live with 6m / rank 40, then switched to 12m / rank 30** after this grid showed it was best on
  CAGR (30.5% against 28.2%) *and* traded less (99 against 127 trades a year), so lower costs and taxes.
- **The ₹100 price filter was dropped.** It helped the noisy 3-month models, but cost 2–4 points of CAGR on
  the 6- and 12-month ones, which I trade.
- **Graduates are kept.** A stock that grows out of the MidSmallcap 400 into the Nifty 100 stays held while
  its rank is good. Selling graduates instead gave 28.6% against 28.2% for 6m / rank 40, a small
  difference, so the live bot keeps its winners.
- **It is not a smooth ride.** 2018 (−30%) and 2025 (−10% while the index was flat) show that momentum can
  lag badly for a year. The edge comes from years like 2020–2021.

Every position of the live and best models, month-by-month growth and the semi-annual review table are on
the [interactive results page](https://claude.ai/artifact/JVLUcZyTQjCH8GiqW1oYrZ).

## How the backtest was built

- **Prices:** NSE's daily price files for every stock, **including ones later delisted**, adjusted for
  splits, bonuses and demergers from NSE corporate-action records. Price returns only (no dividends), like
  the index.
- **Universe:** the Nifty MidSmallcap 400 **rebuilt month by month from NSE press releases**, exactly 400
  stocks at every month end. Using today's list for past years would only include the survivors and
  overstate returns (survivorship bias).
- **Portfolio:** 20 stocks, each new buy sized at account value ÷ 20, 0.25% cost per buy and per sell, no
  withdrawals.
- **Start date:** January 2017, because the 12-month ranking needs a year of history.

**Independent check of the universe.** I later rebuilt the index history a second time from scratch
([pipeline/index_history.py](pipeline/index_history.py)): 365 NSE press releases parsed into 1,342
inclusions and exclusions since April 2016, symbols followed through renames, a review that was cancelled
because of COVID (March 2020) and three revoked changes (2024) handled. Walking back from today's official
list gives zero contradictions, and the change counts match the original backtest on 56 of 67 dates (the
rest are reschedules and revocations). Output: [results/index_history/](results/index_history/).

## The live bot

`app.py` is one process: a web page plus a month-end scheduler.

1. **8:45 AM on the last trading day:** downloads the daily candles it needs for every stock in the
   universe (cached, so the 3 PM run is fast).
2. **3:10 PM:** ranks the universe with live prices and builds the plan: what to sell (rank below the exit
   rank, failed the ₹2 crore/day liquidity filter, or left the universe and isn't a Nifty 100 graduate),
   and what to buy to get back to 20 (equal weight).
3. **Confirm mode:** the page shows every order with its reason and charges, and waits for my approval.
4. **Orders by 3:25 PM** through Kite, with a funds check, fill tracking and the real charges from Kite's
   contract note.
5. **Ledger:** a SQLite book of what this strategy owns, separate from any other holdings in the account,
   with CAGR, 12-month return and XIRR on the page.

| File | What it does |
|---|---|
| [strategy.py](strategy.py) | Filters, ranking, the sell/buy plan, sizing, returns (CAGR, XIRR) |
| [executor.py](executor.py) | Places the orders, waits for fills, records charges |
| [ledger.py](ledger.py) | The strategy's own book of holdings and cash flows (SQLite) |
| [universe.py](universe.py) | Index members from niftyindices.com, NSE holidays, charge rates |
| [kite_client.py](kite_client.py) | Every Kite call: holdings, prices, candles, orders, margins |
| [app.py](app.py), [static/](static/) | Web page and month-end scheduler |
| [config.yaml](config.yaml) | Every rule's number: lookback, exit rank, filters, times |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Deploying it on a server and day-to-day running |

## Tech

Python 3, pandas, FastAPI, APScheduler, SQLite, Kite Connect, pdfplumber (press release parsing), matplotlib, AWS
Lightsail, systemd, Tailscale.

## License

MIT. See [LICENSE](LICENSE).
