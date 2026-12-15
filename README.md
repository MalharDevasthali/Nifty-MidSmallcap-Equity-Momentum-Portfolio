# Nifty MidSmallcap Equity Momentum Portfolio

**Momentum 20**: a rules-based stock portfolio. Once a month it ranks the Nifty MidSmallcap 400 by past
return, holds the strongest 20 stocks and replaces the ones that have weakened. I designed the rules,
backtested 9 variants on 10 years of NSE data, and run it live on Zerodha Kite.

> **Not investment advice.** A personal engineering project. Backtests don't predict future returns,
> and small-cap momentum can fall hard.

## Results

Backtest from Feb 2017 to Oct 2026, after costs.

| | Momentum 20 (live) | Nifty MidSmallcap 400 |
|---|---:|---:|
| CAGR | **30.5%** | 14.9% |
| ₹1 lakh became | **₹13.4 L** | ₹3.9 L |

![Growth of ₹1 lakh](results/growth.png)

Year-by-year returns for every variant: [results/yearly.csv](results/yearly.csv). Every position, buy to
sell: [interactive results page](https://claude.ai/artifact/JVLUcZyTQjCH8GiqW1oYrZ).

## How I chose the rules

Two choices decide a momentum strategy: **how far back to measure momentum**, and **when to give up on a
stock**. I tested 3 values of each, 9 combinations in all.

![CAGR of 9 models](results/cagr_by_model.png)

CAGR, and what ₹1 lakh became:

| Ranking | Exit below rank 20 | Exit below rank 30 | Exit below rank 40 |
|---|---:|---:|---:|
| **3-month** | 15.9% · ₹4.2 L | 17.5% · ₹4.8 L | 15.5% · ₹4.1 L |
| **6-month** | 24.5% · ₹8.5 L | 26.9% · ₹10.2 L | 28.2% · ₹11.2 L *(first live)* |
| **12-month** | 28.1% · ₹11.2 L | **30.5% · ₹13.4 L** *(live now)* | 29.9% · ₹12.8 L |

> [!TIP]
> **Measure momentum over 12 months, not 3.** Short-term returns are mostly noise: the 3-month variants
> barely beat the index and traded twice as often.

> [!IMPORTANT]
> **Don't sell the moment a stock slips.** Holding until it drops out of the top 30, not the top 20, let
> winners run and cut trading by a third. Going wider, to 40, added nothing.

How I got there:

1. **Start with the textbook idea.** Buy last year's winners, rebalance monthly.
2. **Make the backtest honest first.** Using today's index list for past years quietly drops every stock
   that later crashed or delisted, which flatters the results. So I rebuilt the index month by month from
   NSE press releases and used price data that includes delisted stocks.
3. **Test a grid, not one setting.** A single good number can be luck. When neighbouring settings all do
   well, as the 6- and 12-month rows do, the effect is more likely real.
4. **Choose on structure, not on rank.** I went live with 6-month ranking and a top-40 exit. Against the
   12-month / top-30 setup it's a tie: each won 5 of the 10 years, and most of the CAGR gap comes from 2026
   alone. So I didn't pick the "winner". I picked 12-month / top-30 because it trades about 22% less, a
   saving in costs and tax that repeats every year, and accepted its deeper bad years (−30% in 2018).
5. **Test the extras and drop what doesn't help.** A minimum share-price filter cost returns on the
   variants I trade, so it went. Stocks that graduate into the Nifty 100 are kept while their rank holds:
   selling them made no real difference.
6. **Accept the bad years.** Momentum lagged badly in 2018 and 2025. The rules don't change because of
   one rough year.

## Engineering

The bot turns a monthly decision into a safe, mostly hands-off routine. On the last trading day:

1. **8:45 AM:** fetch a year of daily candles for all 400 stocks, so the afternoon run is quick.
2. **3:10 PM:** rank with live prices and build the plan: what to sell, what to buy, how many shares.
3. **Confirm:** a web page shows every order with its reason and its charges, and waits for my OK.
4. **By 3:25 PM:** sells go first, their money funds the buys, and every fill is tracked.

What makes it trustworthy:

- **Its own book.** A SQLite ledger records what *this strategy* owns, separate from anything else in the
  Kite account. It can never sell a stock it didn't buy, and it reports CAGR, 12-month return and XIRR.
- **Real costs, not estimates.** After each fill it pulls Zerodha's own contract-note charges for that
  exact price and quantity, so the ledger's cash matches Kite's to the rupee.
- **Money handled carefully.** Before buying it checks the funds. If they're short, it offers to add money
  or shrink every new buy by the same percentage, and never places a half-funded plan.
- **Guards on every order.** No order after the 3:25 PM deadline, no ETFs or excluded symbols, and the
  scheduled run never places twice on one day. A missed month-end run is flagged, never run late by itself.
- **Survives a flaky outside world.** Kite calls retry on network errors and rate limits. The index list
  and NSE's holiday calendar are cached, so a website that's down falls back to the last good copy.

| File | What it does |
|---|---|
| [strategy.py](strategy.py) | Filters, ranking, the sell/buy plan, sizing, CAGR and XIRR |
| [executor.py](executor.py) | Sells first, waits for fills, then buys; records charges |
| [ledger.py](ledger.py) | The strategy's own book of holdings and cash flows (SQLite) |
| [kite_client.py](kite_client.py) | Every Kite call, with retries and the IPv4-only network fix |
| [universe.py](universe.py) | Index members and holidays, cached with a fallback |
| [app.py](app.py), [static/](static/) | Web page (FastAPI) and the month-end scheduler (APScheduler) |
| [pipeline/index_history.py](pipeline/index_history.py) | Rebuilds the index's past members from 365 NSE press releases |

## Deployment (AWS)

It runs on the same **AWS Lightsail** server in **Mumbai** as my
[intraday options bot](https://github.com/MalharDevasthali/nifty-fno-intraday-reversal):

- **Server:** Ubuntu with a **static IP** whitelisted with Zerodha, as Kite requires for order APIs. AWS
  also gives the server an IPv6 address, which Kite refuses, so the bot forces all its traffic over IPv4.
- **Process:** a **systemd** service that restarts on a crash, with the clock in IST everywhere.
- **Access:** the page listens only on the server and is published over **HTTPS with Tailscale**, so only
  my own devices can reach it. No public port is open.
- **One login, two bots:** Kite needs a fresh login every day. Both bots read one shared token file, so a
  single login serves both.

Setup and day-to-day running: [docs/OPERATIONS.md](docs/OPERATIONS.md).

**Stack:** Python, pandas, FastAPI, APScheduler, SQLite, Kite Connect, pdfplumber, matplotlib, AWS
Lightsail, systemd, Tailscale.

## Limitations

- Price returns only, no dividends; costs modelled at 0.25% per trade.
- Trades are assumed at the closing price; live orders go in a few minutes before the close.
- 10 years is two or three market cycles. Momentum can underperform for a year or more.

## License

MIT. See [LICENSE](LICENSE).
