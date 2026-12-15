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
4. **Go live, then let the data overrule me.** I started with 6-month ranking and a top-40 exit. The grid
   showed 12 months with a top-30 exit was better over the full period *and* traded less, so I switched.
   6-month / top-40 led at most year ends; the gap opened only in 2025–26.
5. **Test the extras and drop what doesn't help.** A minimum share-price filter cost returns on the
   variants I trade, so it went. Stocks that graduate into the Nifty 100 are kept while their rank holds:
   selling them made no real difference.
6. **Accept the bad years.** Momentum lagged badly in 2018 and 2025. The rules don't change because of
   one rough year.

## The live bot

On the last trading day of each month:

1. **8:45 AM:** fetch daily candles for the whole universe.
2. **3:10 PM:** rank with live prices and build the plan: what to sell, and what to buy to get back to 20
   equal-weight stocks.
3. **Confirm:** a web page shows every order with its reason and charges, and waits for my approval.
4. **By 3:25 PM:** place the orders, track fills, record the real charges.

A SQLite ledger keeps the strategy's own holdings separate from anything else in the account.

| File | Role |
|---|---|
| [strategy.py](strategy.py) | Filters, ranking, the plan, sizing, returns |
| [executor.py](executor.py) | Orders and fills |
| [ledger.py](ledger.py) | The strategy's own book |
| [app.py](app.py) | Web page and month-end scheduler |
| [config.yaml](config.yaml) | Every rule's number |
| [pipeline/index_history.py](pipeline/index_history.py) | Rebuilds the index's past members from NSE press releases |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Deploying and running it |

**Stack:** Python, pandas, FastAPI, APScheduler, SQLite, Kite Connect, AWS, systemd, Tailscale.

## Limitations

- Price returns only, no dividends; costs modelled at 0.25% per trade.
- Trades are assumed at the closing price; live orders go in a few minutes before the close.
- 10 years is two or three market cycles. Momentum can underperform for a year or more.

## License

MIT. See [LICENSE](LICENSE).
