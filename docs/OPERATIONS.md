# Momentum 20 (6-month ROI)

Monthly momentum rebalance on Zerodha Kite: on the last trading day of each month at `scan_time`, rank the
Nifty MidSmallcap 400 by 6-month return, sell what dropped out of the top `exit_rank`, buy up to 20 stocks.
`app.py` is one process: the web page plus the month-end scheduler. Rules and numbers: `strategy.py` and
`config.yaml`.

## Rules

- **Ranking:** every stock in `universe_index` (Nifty MidSmallcap 400) that passes the price (`min_price`) and
  liquidity (`min_avg_traded_value_cr`) filters is ranked by its `lookback_months` return, 1 = best.
- **Sells:** a holding is sold when its rank is worse than `exit_rank` (40), it fails a filter, or it left the
  universe (see graduates below).
- **Buys:** the free slots (up to `num_stocks`) are filled from the top of the ranking, MidSmallcap 400 stocks
  only, each sized at AUM ÷ `num_stocks`.
- **Graduates** (`keep_graduates: true`, `graduate_index: Nifty 100`): a holding that dropped out of the
  MidSmallcap 400 because it moved up into the Nifty 100 is kept. It's ranked each month together with the
  universe (one ranking, so its rank compares directly) and sold only if that rank is worse than `exit_rank` or
  it fails the price/liquidity filters. A graduate is never bought fresh. The page marks it "graduated to Nifty
  100" on the holding and in the scan; if it's later sold, the sell reason says so too.
- **Left the universe:** a holding that dropped out of the MidSmallcap 400 and isn't in the Nifty 100 (fell below
  the top 500, delisted, any other removal) is sold with the reason "left the universe (not in Nifty 100)".
- With `keep_graduates: false`, every holding that leaves the MidSmallcap 400 is sold ("left the universe"), as
  before. The Nifty 100 list comes from niftyindices.com like the main list and is saved as
  `data/universe_nifty100.csv`, the fallback if the site can't be reached (copy it to the server with `data/`).

## On the AWS server

Same setup as 5-Min-Reversal: Ubuntu on AWS Lightsail, systemd keeps `app.py` running (restarted on a crash),
reachable only over Tailscale.

- **Page:** https://<your-server>.ts.net:8443. `app.py` listens on `127.0.0.1:8001` only, and
  `tailscale serve` publishes it over HTTPS to your Tailscale devices. The page has no password of its own.
- **Kite login:** press **Login to Kite** on the page. It opens the Reversal page's login
  (https://<your-server>.ts.net/kite/login), because Kite's one redirect URL points at the
  Reversal page (`/kite/callback`). That page saves the day's token to the shared file
  `/home/ubuntu/kite/access_token.txt`; this bot re-reads it, so the badge turns green within a few seconds
  without a restart. A login done straight on the Reversal page works the same way. Reversal's app must be
  running for the login.
- **Orders leave over IPv4 only**, the address whitelisted on Kite (AWS also gives the server IPv6, which Kite
  refuses).
- **Times are IST** everywhere (token date, ledger, scheduler), even if the server's clock is on UTC.

### First install

```bash
cd /home/ubuntu
git clone https://github.com/<you>/Nifty-MidSmallcap-Equity-Momentum-Portfolio.git
cd Nifty-MidSmallcap-Equity-Momentum-Portfolio
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
nano .env
```

Fill in `KITE_API_KEY` / `KITE_API_SECRET` (same Kite app as Reversal) and check `KITE_TOKEN_FILE` is the same
path as in Reversal's `.env`.

**Copy `data/` from the PC** (it isn't in Git): `data/ledger.db` is the momentum book, the only record of what
this bot owns. `data/universe_*.csv` comes along too: it's the fallback if niftyindices.com refuses the
server. (nseindia.com often refuses even the PC; the `holidays` list in config.yaml covers that.) Stop the bot
on the PC afterwards, so only one ledger is in use. From the PC, for example:

```bash
scp -r data ubuntu@<your-server>:/home/ubuntu/Nifty-MidSmallcap-Equity-Momentum-Portfolio/
```

Then start it and publish the page:

```bash
sudo cp deploy/momentum.service /etc/systemd/system/momentum.service
sudo systemctl daemon-reload
sudo systemctl enable --now momentum
sudo tailscale serve --bg --https=8443 8001
```

### Day to day

- Log: the page's Log tab, `logs/run_YYYY-MM.log`, or `journalctl -u momentum -f`. The startup line shows the
  page address, the token file and the login link. Every Kite call is in `logs/api.log`.
- Restart: `sudo systemctl restart momentum`. Update: `git pull`, then restart.
- **Extra rebalances, any day:** press **Run scan** on any market day (mid-month or month-end) and you can
  place the plan, as often as you like, even if another live run already went through this month. The place
  dialog notes when today isn't the month-end run day; the month-end run still happens as usual. The one guard:
  the **scheduled** month-end run (at `scan_time` on the last trading day) doesn't place twice on one day: if a
  live rebalance already went through that day, it only scans. The `order_deadline` still applies to every run.
  Each run is its own row in the Runs list and its own snapshot for Return / CAGR (returns chain run to run).
- **Yearly withdrawal** (`withdraw_pct` when the 12-month return is at least `withdraw_trigger_pct`, once a
  calendar year) is checked only on a month-end run. An extra mid-month rebalance never withdraws.
- **Missed month-end scan:** if the app starts on the month-end day after `scan_time` and today's scan hasn't
  run (in paper mode: no paper run today; otherwise: no live run today), it does **not** run it by
  itself. A banner on the page and a FLAG line in the log say so; press **Run scan** to run it, or leave it. If a
  live run had started and the app stopped mid-way, the banner says to check Kite's orders first.
- **Funds short:** when the buys need more than new money + leftover cash + the day's sale money:
  - **Auto mode is turned off** (`AUTO_MODE_ENABLED = False` in app.py): only paper and confirm can be
    chosen, and a saved "auto" loads as confirm. When it was on, auto mode didn't wait. It applies **Buy smaller** by itself (every new buy shrunk by the same
    percentage until it fits), re-prices the charges, logs "Funds short by ₹X: auto mode bought smaller, buys
    scaled to Y%" and places the orders. Only if it still can't fit (the withdrawal alone needs more than the
    money available) does it stop and wait for your choice on the page.
  - **Confirm mode** shows the choices (I added funds, recheck; Buy smaller; Cancel) and waits.
  - **Paper mode** only logs the plan, as before.
- **Money in and leftover cash.** The amount you type in the cash row is always **new money**, recorded in
  full as funds added, so total funds added stays a round number. **Leftover cash** is momentum money already
  in Kite but in no stock (sale money a rebalance didn't spend, whole-share rounding); it's shown in the cash
  row and the Ledger tab, and it's used automatically by the next rebalance or top-up.
  - **Set for rebalance**: saved as "Kite cash to use" (the new money) for the next month-end run. Nothing is
    bought now. The run sizes and funds the buys from new money + leftover cash + sale money. The new money is
    recorded as funds added just before the run (removed again if the run fails before any order fills). The
    plan shows "Minimum new money to add". Resets to ₹0 after the run.
  - **Top up now…**: any market day before `order_deadline`. Splits new money + leftover cash equally across
    every held stock (whole shares; rounding leftovers buy one more share of whichever stock got the least),
    shows the orders to confirm, places CNC market buys, and records the new money as funds added (today) once
    a buy fills. It can't use new money already set for the rebalance. Paper mode only logs it.
  - **Reinvest leftover…**: shown once leftover cash is ₹40,000 or more. Same as a top-up with no new money:
    the leftover is spread equally across every held stock, and funds added doesn't change.
  - Top-ups and reinvests aren't rebalances: they never stop the scheduled month-end run.
  - **Charges come out of leftover cash**, as they do in Kite. Each fill's charges are Zerodha's own (Kite's
    contract note at the actual fill price and qty, plus the DP charge per stock sold), so after a run the
    leftover cash matches what Kite actually deducted. The confirm dialogs show an estimate first.
  - **Return / CAGR** compares funds added with stocks + leftover cash (after charges); idle leftover simply
    earns nothing.

## Settings

`config.yaml` (in Git) holds the defaults. The page's Settings panel, "Kite cash to use" and the reset to ₹0
after a live run save to `data/settings.yaml` (not in Git), loaded on top of the defaults. Only settings that
differ from `config.yaml` are saved, so `git pull` never conflicts and a default changed in Git still applies
unless you've changed that setting yourself. To go back to a default, delete its line from
`data/settings.yaml` and restart.

`.env` keys (see `.env.example`):

| Key | Default | |
|---|---|---|
| `KITE_API_KEY`, `KITE_API_SECRET` | | Kite Connect app |
| `KITE_TOKEN_FILE` | `kite_token_file` in config.yaml | Shared daily token, written by the Reversal page |
| `WEB_HOST`, `WEB_PORT` | `127.0.0.1`, `8001` | Where the page listens |
| `PAGE_URL` | `https://<your-server>.ts.net:8443` | Shown in the startup log |
| `LOGIN_PAGE_URL` | `https://<your-server>.ts.net/kite/login` | Where Login to Kite goes |

## On the PC

`.venv\Scripts\python.exe app.py` opens http://127.0.0.1:8001 in the browser (`--no-browser` to skip). The
Login button still goes to the Reversal page on the server, so on the PC set `KITE_TOKEN_FILE` to a token file
that's kept up to date, or use the server.
