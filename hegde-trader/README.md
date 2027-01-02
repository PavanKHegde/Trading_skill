# Hegde Trader

Tools for trading Indian (NSE) stocks, in two parts:

- **Live Signals screen:** a web page on your own computer that shows when to buy, the stop-loss, the target and when to
  sell. It has separate tabs for swing, intraday and short-term (up to 2 months) trades. It cannot place an order: you
  place every trade yourself in the Groww app.
- **Agent skills:** twelve skills for an AI coding agent, covering research, trade plans, position sizing, risk checks
  and paper trading.

> **Not investment advice.** This is personal research tooling, used at your own risk. It is not a SEBI-registered
> adviser or research analyst. The intraday and short-term tabs are for practice: follow them on paper before you use
> real money.

## Start the screen

You need Python 3.10 or newer.

```bash
git clone https://github.com/PavanKHegde/Trading_skill.git
cd Trading_skill/hegde-trader
python3 -m venv .venv && source .venv/bin/activate       # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
cp trader/config.json.example trader/config.json         # then set capital_inr to your own amount
python -m app                                            # real prices from Yahoo Finance
```

Open **http://127.0.0.1:8750**. Only this computer can open the page. Press Ctrl+C in the terminal to stop it.

- **Try it first:** `DATA_PROVIDER=demo python -m app` runs the swing tab on invented stocks at any time of day.
- **Keep a Mac awake** while it runs: `caffeinate -i python -m app`.
- **Provider and port:** copy `.env.example` to `.env` and edit it.

## The tabs

| Tab | What it shows |
| --- | --- |
| Signals | Swing trades in your watchlist, held for up to 15 trading days |
| Intraday | Same-day trades in your watchlist, sold by 15:05. You can also check any NSE stock by name |
| Short term | The best of the NIFTY 100, held for up to about 2 months, with a company check for each stock |
| Plan | What to watch on the next trading day, ready after 15:45 IST |
| My trades | The trades you recorded with "I bought", with charges and results |
| App record | Every signal the app gave, counted as if each one had been bought |

My trades and App record are for swing trades. Intraday and Short term keep their own on their tabs.

## A trading day

1. Start the app before 09:15 IST, open the page and press **Turn on alerts**.
2. On **BUY SIGNAL**, open the trade card. Check the live price in Groww and pay no more than the highest price shown.
3. Buy in Groww: **Delivery** for swing and short term, **Intraday** for intraday. Place the stop-loss order right away.
   For short term, use a GTT order.
4. Press **I bought** and enter your price. The app then works out your own levels and follows the trade.
5. On **SELL IN GROWW**, sell, cancel any stop-loss order still open, and press **I sold**.

Alerts work only while the page is open. The app is not a stop-loss: keep the order in Groww.

## How signals are chosen

| | Swing | Intraday (practice) | Short term (practice) |
| --- | --- | --- | --- |
| Stocks | Your watchlist, up to 25 | Your watchlist, up to 25 | NIFTY 100 |
| Buy when | The price reaches its 20-day high in an uptrend | At 10:15 it is above its 20-day high, on at least twice its usual volume | It ranks in the best 10 for price and profit growth, in an uptrend |
| New signals | Market hours | Once a day, at 10:15 | 09:30 to 15:00 |
| Stop-loss | 1.5 x ATR below | Half the usual daily range below | 3 x ATR below |
| Target | 2 x the risk | 2 x the risk | 4 x the risk |
| Sell at the latest | After 15 trading days | 15:05 the same day | After 42 trading days, or when new results are weak |
| Price can be at most | 20 minutes old | 2 minutes old | 20 minutes old |
| Code | `app/rules.py` | `app/intraday_rules.py` | `app/short_rules.py` |

ATR is the stock's usual daily move over 14 days. Quantity is the smaller of two limits: 1% of your capital at risk, or
20% of it in one stock. Both come from `trader/config.json`, and charges are not part of that sum.

**Swing.** An uptrend means the last close is above the 50-day average, and the 20-day average is above the 50-day one
(both exponential). A stock that jumps far past the level before it can be bought gives no signal.

**Intraday.** There is one decision a day, when the first hour ends at 10:15, and most days end without a trade. The price
must also be in the top 30% of that hour's range, so a stock that is already falling back is left alone. Buy within 10
minutes or not at all. `app/intraday_checks.py` allows a signal only if the stock:

- is in the NIFTY 100 or the Midcap 150, because the rules lost money on smaller companies,
- trades enough value each day (`mis_min_traded_value_cr`) and usually moves 1% to 5% a day,
- opened within 3% of the last close, and has had no company results since the last session,
- has a gap of at most 0.10% between buyers and sellers.

There are no signals on RBI decision or Budget days. Buy signals also stop for the day at `max_orders_per_day` trades or a
loss of `daily_loss_limit_pct`, counted from the trades you record. `allow_intraday` is for the agent skills and does
not switch this tab.

**Check a stock (Intraday tab).** Type a name or an NSE symbol, such as Tata Steel. The app reads its prices, results
dates and news, then shows:

- **When to buy:** now, only after a BUY SIGNAL at the price shown, or not at all, with the reason.
- **When to sell:** the target, the stop-loss or 15:05, whichever comes first, and the price that covers the charges.
- **The factors for and against:** the 20-day high, the NIFTY 50, the stock's strength against it, India VIX, the daily
  trend, the day's average price (VWAP), volume against the same time on other days, the 5-minute trend, MACD and RSI.
- **The safety checks, prices to know, and news** of the last 3 days.

The entry and exit rules are the same as for the watchlist. The app follows the stock, with alerts, until the session ends
(a check after 15:30 is for the next session), and up to 10 stocks at a time. A signal that was over before you asked
shows as MISSED and is not counted in the app's record. A serious exchange filing since the last session stops a signal.
The factors only inform: see [Past results](#past-results).

Yahoo sometimes leaves out the last session's daily candle. The Intraday tab then uses that session's 5-minute prices.

**Short term.** Stocks are ranked by their 6- and 12-month gains (without the latest month, divided by how much they
swing), by profit growth in the last results (counts double) and by how far those results beat the estimate. A stock is
bought only if:

- profit per share grew on a year ago, and the results did not miss the estimate by 5% or more,
- its last close is above the 50-day average, and that is above the 200-day average,
- the NIFTY 50 is above its own 200-day average.

There are at most 5 stocks at a time and 2 from one industry. After an exit, the same stock rests for 21 trading days. A
signal can be bought for 3 trading days, up to its highest price.

### Past results

Each tab shows its current figures. Read them before you trust a signal.

- **Intraday:** about break-even after charges, and not a proven way to earn. In 2025 and 2026 the rules made 155 trades
  in the NIFTY 100 and Midcap 150. 44% made money, and the average was −0.01% a trade (NIFTY 100 −0.14%, Midcap 150
  +0.09%). On small companies they lost 0.27% a trade. They replaced a rule that bought every breakout of the first 15
  minutes: from 25 November to 31 December 2026, on the NIFTY 100 and ₹40,000, that one made 441 trades and lost ₹17,427,
  while these made 14 and lost ₹192. With 10 stocks on the watchlist, expect only a few signals in two months.
- **Short term:** the rules were chosen on 2017-2021 and checked on 2022-2026. There they made about ₹9,200 on ₹40,000
  after charges (average of six start dates), while the NIFTY 50 rose over 40%. 28 of 83 one-year periods lost money, and
  so did 2022 and 2026. The test uses today's NIFTY 100, which flatters it.

## Company check (short term)

Click a stock on the Short term tab to see:

- **Results:** its quarterly reports (sales, EBITDA, net profit), and the last results against a year ago and against
  analysts' estimates. EBITDA is left out for banks and lenders.
- **What comes next:** forecast profit and sales for the next two quarters and the next year, changes in those
  forecasts, price targets, and the next results date. An announced board meeting replaces the estimated date.
- **Strength of the business:** sales growth, debt, cash from the business, margins and industry strength.
- **What insiders reported:** purchases and sales by promoters and directors, and promoter pledges.
- **Block deals and large shareholders:** deals that a newspaper or a filing has reported. The full list is NSE's.
- **What management said:** investor meetings, call transcripts and results-call highlights.
- **News and filings:** headlines, order wins, dividends, splits and other exchange filings.

The newest headline or filing of the last 7 days is also in the table, under the stock.

These inform you and do not change the ranking. Most of them could not be tested on the past, and industry strength was
tested and did not help. A buy signal is stopped only by:

- a quarterly report that shows lower profit than a year ago. Yahoo's results list can mix a company's own accounts with
  its group accounts, and has shown strong growth where the report showed a loss,
- a quarterly report that has not been read yet, or results that are due but whose figures have not arrived,
- a serious filing in the last 30 days: fraud, a default, an auditor resigning or a rating cut. It also stops a signal
  that is already open. If you own the stock, the app asks you to read the filing and decide, because it cannot judge it.

The past test uses the results list only, because Yahoo has just over a year of quarterly reports. Live signals are
therefore a little fewer than in the test.

**Only published information is used.** Trading on unpublished company information (results, deals or meetings nobody has
announced) is illegal in India under SEBI's insider trading rules, even when someone else passed it on.

**Not checked on any tab:** exchange watch lists (ASM/GSM), NSE's full list of bulk and block deals (the stock's page
links to it) and circuit limits. The app lists news on the Short term tab and for stocks you check by name on the
Intraday tab, and does not judge it.

## Where the data comes from

- **Prices, results, reports, forecasts, insider trades:** Yahoo Finance, which is unofficial and can be late, incomplete
  or wrong. If a figure looks extreme, check it on Screener through the link on the stock's page.
- **Filings and news:** NSE's public RSS feeds (announcements, board meetings, dividends and splits, large deals, pledges
  and shareholding), and the feeds of CNBC-TV18, Economic Times, Mint and BusinessLine, once an
  hour. NSE's terms forbid automated collection from its web pages, so the app does not do that. Feeds hold recent items
  only, so filings from days when the app is off can be missed.
- **If a source fails**, the page says so. The app never switches provider by itself and never fills in a price.

## Your files

Everything personal stays in `trader/` and is not in git.

| File | What it holds |
| --- | --- |
| `trader/config.json` | Capital and risk limits |
| `trader/watchlist.json` | Stocks for the swing and intraday tabs (or use "Edit watchlist" on the page) |
| `trader/live_signals_yahoo.db` | Swing signals and trades |
| `trader/live_signals_yahoo_intraday.db`, `trader/live_signals_yahoo_short.db` | The same for the other two tabs |

Back up `trader/live_signals_yahoo*.db` if you care about your trade history.

## Agent skills

The skills work with any agent that reads the `SKILL.md` convention. They start in paper mode. No live order goes out
without a risk PASS, your explicit yes for that single order, and your Allow on the agent's permission prompt.

Ask your agent **"/ind-trader RELIANCE"**, or run the steps yourself:

```bash
python skills/ind-trader/scripts/status.py                   # market session, freshness, next step
python skills/ind-technical/scripts/mtf.py RELIANCE          # weekly -> daily -> intraday confluence
python skills/ind-plan/scripts/plan.py build RELIANCE        # entry, ATR stop, R targets, trail
python skills/ind-timemachine/scripts/timemachine.py RELIANCE --from-plan   # replay + 10,000-run Monte Carlo
python skills/ind-budget/scripts/size.py plan                # INR sizing -> orders.json
python skills/ind-risk/scripts/check.py                      # hard PASS / BLOCK
python skills/ind-broker/scripts/broker.py show              # tickets; approve one; execute (paper)
```

`ind-risk` needs `trader/outputs/market_snapshot.json` (price, circuit band, market cap, traded value, sector,
surveillance). `ind-screener` writes it, or add the rows yourself from Groww quotes. Missing liquidity data is a BLOCK,
by design. The daily routine and the paper-to-live checklist are in [RUNBOOK.md](RUNBOOK.md).

| # | skill | does | writes |
| --- | --- | --- | --- |
| 01 | `ind-trader` | orchestrator, rules, status | - |
| 02 | `ind-regime` | NIFTY trend, India VIX, FII/DII, GIFT Nifty, breadth -> exposure multiplier | regime.json |
| 03 | `ind-screener` | Screener.in fundamentals + liquidity hygiene + surveillance exclusion | screen.json, market_snapshot.json |
| 04 | `ind-analyst` | forensic red flags: pledge, CFO/PAT, leverage, auditor, valuation | analysis.json |
| 05 | `ind-smartmoney` | bulk/block deals, SEBI PIT insider trades, pledges | smartmoney.json |
| 06 | `ind-news` | NSE/BSE announcements, results dates, expiries, holidays | events.json |
| 07 | `ind-technical` | MTF confluence, RSI divergence, Fibonacci, S/R, ATR, ADX, Chandelier | technical.json |
| 08 | `ind-plan` | validated plan.json: entry, stop, targets, ATR trail, time stop | plan.json |
| 09 | `ind-timemachine` | walk-forward replay with Indian costs + seeded Monte Carlo | replay.json |
| 10 | `ind-budget` | INR sizing, cash buffer, position/sector caps, lots | orders.json |
| 11 | `ind-risk` | hard deterministic gate | risk_verdict.json |
| 12 | `ind-broker` | tickets, paper/MCP/API/Chrome-assisted execution, exit monitor, GTT/SL-L guide, journal + tax | tickets.json, journal.json |

### Any amount, any chat

State the amount and style in the chat ("I have ₹40,000, find me a swing trade"), or pass them:

```bash
python skills/ind-plan/scripts/plan.py build SYM --budget 40000 --style swing
python skills/ind-budget/scripts/size.py affordable --budget 40000     # which analysed stocks fit
python -m shared.position_monitor                                      # HOLD / TRAIL_STOP / EXIT_*
```

Intraday (MIS) needs `allow_intraday: true`, today's 5m bars (`--style intraday --intraday FILE`) and is limited to
entries between 09:30 and 14:30 IST. Small amounts often fail the charge test: Groww's minimum brokerage and the DP fee
on delivery sells are fixed costs. The skills also subtract charges and a cash buffer, so they can suggest fewer shares
than the screen.

## Orders through an agent (optional)

The Live Signals screen uses none of this. It is only for the agent skills.

### Groww MCP

```bash
cp .mcp.json.example .mcp.json                   # Groww hosted MCP: https://mcp.groww.in/mcp
# merge agent-settings.json.example into your agent's project settings so order tools always ask
```

In your MCP client's menu (usually `/mcp`), choose **groww**, then **Authenticate** (OAuth in the browser; the session
lasts a day). Set `"broker_mode": "groww_mcp"` in `trader/config.json`. Then once per session:

```bash
python -m shared.brokers.capabilities --tools "<the MCP tool names your agent lists>"
```

This tells the skills whether they can place orders through MCP or should hand you a ticket to place in the Groww app.
**Selling holdings needs DDPI** enabled in the Groww app.

### First Live MCP Discovery (do this before any order)

On 10 Dec 2026 the hosted Groww server listed 31 tools and **none that place, modify or cancel an
order**, although its consent screen asks for order access. Expect ticket-only execution: you place
the order in the Groww app. Check your own list, because Groww can add tools.

Command-line sign-in to the Groww server failed that day with "Invalid redirect URL". Adding it as a
custom connector in your assistant app worked; remove any local `groww` entry first, since it hides a
connector with the same address.

1. Connect `https://mcp.groww.in/mcp` first, on its own, and authenticate.
2. List the discovered Groww tool names (your agent's MCP menu shows them).
3. Update your agent's settings file so **every** discovered order, modify and cancel tool (including
   GTT and exit/square-off tools) is pinned under `permissions.ask`, never `allow`.
4. Run `python -m shared.brokers.capabilities --tools "<the names>"` and compare: any tool that can
   change an order and is not under `ask` means do not trade yet.

`.mcp.json.example` also lists NSE's two official servers (no auth): `nse-bhavcopy` (end-of-day,
**unadjusted** for splits and bonuses) and `cm-market` (cash quotes delayed 1-3 minutes).

### Chrome-assisted orders (`groww_chrome`)

The agent opens the stock on groww.in, fills in side, product, quantity and limit price, outlines the form, prints the
summary and stops. **You click the final Buy or Sell.** It never handles your password, MPIN or OTP. The stop before the
final button is a rule the agent follows, backed by your permission prompts; the code cannot intercept a browser click,
so read each prompt. Check that Groww's terms allow your use of browser automation.

1. `.mcp.json.example` includes `chrome-devtools` with `--autoConnect`. It needs Node and Chrome 144+.
2. In Chrome, turn on remote debugging at `chrome://inspect/#remote-debugging` and Allow the prompt when the agent
   connects. Use a Chrome profile that holds only Groww.
3. Merge `agent-settings.json.example`, log in to groww.in yourself, and set `"broker_mode": "groww_chrome"` in
   `trader/config.json`.

## Folders

```text
shared/india_constants.py   every rate, charge, tax rule, holiday, lot size and filter (LAST_VERIFIED_DATE + 120-day warning)
shared/charges_calc.py      Groww + STT + exchange + SEBI + stamp + GST + DP, net P&L, breakeven
shared/market_calendar.py   trading days, T+1, holiday-shifted NIFTY (Tue) / SENSEX (Thu) expiries, session phase
shared/symbols.py           .NS/.BO <-> exchange <-> NSE_SYMBOL, dots never become dashes
shared/indicators.py        RSI, MACD, EMA/SMA, ATR, ADX, Bollinger, VWAP, Fibonacci, divergence, Chandelier, S/R
shared/risk_engine.py       PASS/BLOCK rules        shared/replay_engine.py   replay + Monte Carlo
shared/derivatives.py       F&O order fields and the fail-closed gate (paper only)
shared/review.py            weekly review figures
shared/sizing.py            position sizing         shared/plan_schema.py     plan.json schema
shared/research.py          regime, screen, red flags, smart money, event risk scorers
shared/technical.py         MTF confluence + plan builder
shared/tickets.py           three-gate tickets      shared/journal.py         journal + FY tax estimate
shared/tax_rules.py         STCG/LTCG/speculative/F&O heads and set-off rules
shared/data_provider.py     cache -> yfinance (.NS/.BO), or CSV/JSON (incl. saved Groww MCP candles)
shared/session.py           per-chat budget, style, leverage      shared/affordability.py   what fits a budget
shared/intraday.py          ORB and VWAP pullback setups
shared/position_monitor.py  stop / trail / target / time exits for open trades
app/                        Live Signals screen: engine, store, server, providers/ (yahoo, demo), static/ (the page)
app/rules.py                swing rules             app/intraday_rules.py, intraday_checks.py   intraday rules
app/intraday_factors.py     factors of the stock check   app/midcap150.py, nifty100.py   index lists
app/short_rules.py          short-term rules        app/company.py, company_checks.py, feeds.py   company data
shared/brokers/             base (Order, ApprovedTicket), paper_broker, groww_chrome, capabilities
skills/<name>/SKILL.md + scripts/   trader/ (gitignored runtime state)   tests/
```

## Keeping it current

- **Market rules:** all rates, charges, lot sizes and holidays live in `shared/india_constants.py`, last verified
  **10 Dec 2026**. Every skill script shows `constants_warning` once they are more than 120 days old. Then re-verify STT,
  NSE/BSE transaction charges, Groww pricing, lot sizes and the holiday list.
- **Holidays:** NSE publishes the next year's list in December. 2027 is loaded from circular NSE/CMTR/78111; 2028 dates
  only know fixed national holidays and are flagged `calendar_known: false`.
- **RBI dates** are loaded up to 31 Mar 2027. Add the next ones to `EVENT_DAYS` in `app/intraday_checks.py`.
- **NIFTY 100 and Midcap 150:** NSE changes both at the end of March and September. Update `STOCKS` and `AS_OF` in
  `app/nifty100.py` and `app/midcap150.py` from the links in those files. Yahoo sometimes misses a bonus or demerger, and
  such a stock is then ranked too low on the Short term tab until a year has passed.

## Tests

```bash
python -m pytest        # over 600 tests, all offline
```

## Credits

Hegde Trader is built on [india-trader-skills](https://github.com/jeeva-dev06/india-trader-skills) and on ideas, rules and
some adapted code from six more MIT projects; see [CREDITS.md](CREDITS.md). MIT licensed, see [LICENSE](LICENSE).
