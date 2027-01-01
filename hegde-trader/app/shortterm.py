"""The Short term screen: which NIFTY 100 stocks to hold for up to two months, and when to sell them.

Prices and past results choose the stocks (short_rules); company.py adds what else is known about each one.
It works beside the swing and intraday screens: its own prices, signals, trades and record. It asks for the
daily candles of all stocks up to three times a day, and for prices of the few stocks on screen every 5 minutes.
"""
from __future__ import annotations

import datetime as dt

from shared.charges_calc import inr
from shared.market_calendar import is_trading_day, market_status
from shared.workspace import home, load_config

from . import company_checks as cc
from . import feeds, nifty100, rules
from . import short_rules as sr
from .company import CompanyDesk
from .engine import DAILY_RETRY, NO_TRADE, STALE, TOO_EXPENSIVE, URGENCY, WAIT, Engine, UserError, _day
from .intraday_rules import stop_order
from .providers import ProviderError, RateLimited
from .store import Store

BUY_FROM, BUY_TO = dt.time(9, 30), dt.time(15, 0)      # new signals: after the opening rush, with time left to buy
BUY_DAYS = 3                                 # trading days a signal can still be bought, below its highest price
FETCH_EVERY, NEW_LIST_WAIT = 300, 60         # seconds
YEARS = 6                                    # one to warm up, about five for the replay
MAX_MISSING = 10                             # more stocks than this without a price: the ranking cannot be trusted
INDEX = sr.INDEX
READ_IT = "The app cannot judge it. Read it today and decide whether to sell."


class ShortTermEngine(Engine):
    hold_text = "Signal open, but don't buy now."

    def __init__(self, main: Engine, store: Store, stocks: dict[str, tuple[str, str]] = nifty100.STOCKS,
                 get=feeds._get):
        self.stocks = stocks                                   # {symbol: (company, industry)}
        self._industry = {s: v[1] for s, v in stocks.items()}
        self._facts: dict[str, dict] = {}                      # {symbol: {date: fact}}
        self._ranks: tuple = (None, None)                      # (what it was worked out from, ranking)
        self._replay: tuple = (None, None)
        self._new_list = False
        super().__init__(main.provider, store, clock=main._clock, interval=FETCH_EVERY)
        self.main = main
        self._stores = main._stores
        self._stores.append(store)                             # every screen spends the same capital
        self.desk = CompanyDesk(self.provider, stocks, self._clock, get)
        self._study(self._daily)
        main.short = self

    # ================================================================ fetching
    def refresh(self) -> bool:
        if self.main._backoff:                                 # Yahoo asked the app to slow down
            return False
        now = self.provider.now()
        self._new_list = self.desk.update_results(now)         # first, so no signal comes from yesterday's results
        if self._new_list:
            self._study({})
        self.desk.update_feeds(now)                            # and none against a filing that is already out
        asked = super().refresh()
        arrived = asked and self.desk.update_figures(now, self._symbols())
        if (self._new_list or arrived) and not self._backoff:  # prices came before the list or the reports were known
            self._next_try = min(self._next_try, self._clock() + NEW_LIST_WAIT)
        self._update_replay()
        return asked

    def _symbols(self) -> list[str]:
        """What is open or has just ended, then the strongest stocks: only these need prices during the day."""
        now = self.provider.now()
        ended = [s["symbol"] for s in self.store.signals() if s["status"] == "CLOSED" and self._show_exit(s, now)]
        top = self._ranking(self._view_day(now))["order"][:sr.TOP]
        return list(dict.fromkeys([*self.store.tracked_symbols(), *ended, *top]))

    def _daily_due(self, symbols: list[str], now: dt.datetime) -> list[str]:
        """All stocks and the index, whatever is on screen. A stock without prices is asked for again later."""
        everyone = [INDEX, *self.stocks, *(s for s in self.store.tracked_symbols() if s not in self.stocks)]
        key, last, clock = self._daily_epoch(now), self._last_complete_day(now), self._clock()
        return [s for s in everyone
                if (self._daily_key.get(s) != key or self._daily[s][-1]["date"] < last)
                and (clock - self._daily_tried.get(s, float("-inf")) >= DAILY_RETRY)]

    def _ask_daily(self, symbols: list[str]) -> tuple[dict[str, list[dict]], dict[str, str]]:
        try:
            return self.provider.daily(symbols, years=YEARS)
        except RateLimited:
            raise
        except ProviderError as e:
            if len(symbols) > MAX_MISSING:
                raise
            return {}, {s: str(e) for s in symbols}            # a few stocks without prices do not stop the rest

    def _keep_daily(self, bars: dict[str, list[dict]], now: dt.datetime) -> None:
        super()._keep_daily(bars, now)
        self._study({s: self._daily[s] for s in bars if s in self._daily})
        self._new_list = True

    def _cache_path(self):
        return home() / "cache" / f"live_signals_short_daily_{self.provider.name}.json"

    # ================================================================ choosing stocks
    def _study(self, daily: dict[str, list[dict]]) -> None:
        found = {s: {b["date"]: f for b, f in zip(rows, sr.facts(rows)) if f} for s, rows in daily.items()}
        with self._lock:
            self._facts.update(found)
            self._ranks = (None, None)

    def _ranking(self, day: dt.date) -> dict:
        """The order of all stocks for a purchase on `day`, from what was known before it."""
        with self._lock:
            if self._ranks[0] != day:
                known, missing = {}, []
                for s in (INDEX, *self.stocks):
                    rows = self._daily_before(s, day)
                    fact = self._facts[s].get(rows[-1]["date"]) if rows and s in self._facts else None
                    if fact:
                        known[s] = fact
                    elif not rows:
                        missing.append(s)                      # others have less than a year of prices
                index = known.pop(INDEX, None)
                priced = index is not None and len(missing) <= MAX_MISSING
                ready = priced and self.desk.ready(day)
                last = {s: self.desk.last(s, day) for s in known}
                self._ranks = (day, {"order": sr.rank(known, last) if ready else [], "facts": known, "missing": missing,
                                     "ready": ready, "waiting": None if ready else "results" if priced else "prices",
                                     "strong": sr.strong_industries(known, self._industry),
                                     "index_up": ready and sr.index_up(index)})
            return self._ranks[1]

    def _choices(self, day: dt.date, now: dt.datetime, config: dict) -> dict[str, str | None]:
        """The strongest stocks that are not open, best first: {symbol: None to buy it, or why not}."""
        ranking = self._ranking(day)
        # A place freed during the day is used on the next one, as in the replay.
        held = [s["symbol"] for s in self.store.signals()
                if s["status"] == "OPEN" or (s["status"] == "CLOSED" and s["exit_time"].date() >= day)]
        out: dict[str, str | None] = {}
        for s in ranking["order"][:sr.TOP]:
            if s in held:
                continue
            out[s] = self._why_not(s, day, now, ranking, held, config)
            if out[s] is None:
                held.append(s)
        return out

    def _why_not(self, s: str, day: dt.date, now: dt.datetime, ranking: dict, held: list[str],
                 config: dict) -> str | None:
        fact, last, price = ranking["facts"][s], self.store.last_closed_signal(s), self._price(s, now)
        plan = sr.levels(fact["close"], fact["atr"])
        industry = self.stocks[s][1]
        if not ranking["index_up"]:
            return "No new buys while the NIFTY 50 is below its 200-day average"
        if why := sr.no_uptrend(fact) or self.desk.stops(s, day):
            return why
        if last and day <= (rest := sr.days_later(last["exit_time"].date(), sr.REST_DAYS)[0]):
            return f"Its last signal ended on {_day(last['exit_time'].date())}. No new one until after {_day(rest)}"
        if rules.quantity(plan["entry"], plan["stop"], config) == 0:
            return TOO_EXPENSIVE
        if price and price["as_of"].date() == day and sr.moved_too_far(price["value"], fact):
            return "The price has moved too far from the last close today"
        if sum(self.stocks.get(h, ("", ""))[1] == industry for h in held) >= sr.PER_INDUSTRY:
            return f"Next in line. Already {sr.PER_INDUSTRY} stocks from {industry}"
        if len(held) >= sr.PLACES:
            return f"Next in line. All {sr.PLACES} places are taken"
        return None

    # ================================================================ signals and trades
    def _process(self, now: dt.datetime) -> None:
        config = load_config()
        for s in self.store.tracked_symbols():
            if sig := self.store.open_signal(s):
                self._follow_signal(sig, now)
            if trade := self.store.open_trade(s):
                self._follow_trade(trade, now)
        if is_trading_day(now.date()) and BUY_FROM <= now.time() < BUY_TO:
            for s, why_not in self._choices(now.date(), now, config).items():
                if why_not is None:
                    self._open_signal(s, now, config)
        for s in self.store.tracked_symbols():
            self._announce_buy(s, now)

    def _open_signal(self, symbol: str, now: dt.datetime, config: dict) -> None:
        price, today = self._price(symbol, now), now.date()
        if not price or price["stale"] or price["as_of"].date() != today:
            return                                             # its place stays free until a price arrives
        fact, ref = self._ranking(today)["facts"][symbol], self._daily_before(symbol, today)[-1]
        p = sr.levels(price["value"], fact["atr"])
        until, confirmed = sr.days_later(today, sr.HOLD_DAYS)
        if qty := rules.quantity(p["entry"], p["stop"], config):
            self.store.add_signal({
                "symbol": symbol, "entry_date": today, "entry_time": price["as_of"], "detected_at": now,
                "level": fact["close"], "atr": fact["atr"], **p, "qty": qty, "exit_by": until,
                "exit_by_confirmed": int(confirmed), "ref_date": ref["date"], "ref_close": ref["close"]})

    def _weak(self, rec: dict, bought: dt.date, now: dt.datetime) -> dict | None:
        """An exit at the latest price when results since the purchase were weak, once the market trades again."""
        price, last = self._price(rec["symbol"], now), self.desk.last(rec["symbol"], now.date())
        why = sr.weak_since(last, bought)
        if not why or not price or price["stale"] or price["as_of"].date() != now.date():
            return None
        return {"reason": sr.WEAK, "price": price["value"], "t": price["as_of"],
                "why": f"{why} ({_day(last['date'])})."}

    def _follow_signal(self, sig: dict, now: dt.datetime) -> None:
        super()._follow_signal(sig, now)
        if self.store.signal(sig["id"])["status"] == "OPEN" and (hit := self._weak(sig, sig["entry_date"], now)):
            self.store.update_signal(sig["id"], status="CLOSED", exit_time=hit["t"], exit_price=hit["price"],
                                     exit_reason=hit["reason"], exit_detected=now)

    def _follow_trade(self, tr: dict, now: dt.datetime) -> None:
        super()._follow_trade(tr, now)
        tr = self.store.trade(tr["id"])
        if tr["alert_reason"] or tr["paused"]:
            return
        if hit := self._weak(tr, tr["buy_time"].date(), now):
            self._alert_sell(tr, hit, f"{hit['why']} Sell today, and cancel the stop-loss order in Groww.", now)
        elif filing := self.desk.serious(tr["symbol"], tr["buy_time"].date()):
            self.store.add_alert(self._alert_key(f"filing:{filing['time'].isoformat()}", tr), now, "CHECK",
                                 tr["symbol"], f"{tr['symbol']}: read this filing",
                                 f"{self.desk.serious_text(filing)}. {READ_IT}")

    def _too_late(self, sig: dict, now: dt.datetime) -> str | None:
        if filing := self.desk.serious(sig["symbol"], sig["entry_date"]):
            return self.desk.serious_text(filing)
        last = sr.days_later(sig["entry_date"], BUY_DAYS - 1)[0]
        return f"The signal could be bought until {_day(last)}" if now.date() > last else None

    @staticmethod
    def _target(price: float, risk: float) -> float:
        return sr.target(price, risk)

    # ================================================================ the screen
    def _row(self, symbol: str, now: dt.datetime, config: dict) -> dict:
        row, today = super()._row(symbol, now, config), now.date()
        ranking = self._ranking(self._view_day(now))
        fact, order = ranking["facts"].get(symbol), ranking["order"]
        name, industry = self.stocks.get(symbol, (symbol, ""))
        paid = row["entry"] or row["level"]
        day, price = self._view_day(now), row["price"] and row["price"]["value"]
        due, last = self.desk.next_date(symbol, today), self.desk.last(symbol, day)
        oks = [c["ok"] for c in self._checks(symbol, day, price)]
        filing = self.desk.serious(symbol, row["entry_time"].date()) if row["trade_id"] else None
        return {**row, "name": name, "industry": industry,
                "rank": order.index(symbol) + 1 if symbol in order else None,
                "gain6": round(fact["gain6"] * 100) if fact else None,
                "gain12": round(fact["gain12"] * 100) if fact else None,
                "results": due if due and (not row["exit_by"] or due <= row["exit_by"]) else None,
                "news": self.desk.latest(symbol, now),
                "filing": filing and {k: filing[k] for k in ("title", "link", "time")},
                "growth": last and last["growth"], "beat": last and last["beat"],
                "checks": {"good": oks.count(True), "look": oks.count(False), "unknown": oks.count(None)},
                "stop_order": stop_order(row["stop"]) if row["stop"] else None,
                "cost": rules.r2(paid * row["qty"]) if paid and row["qty"] else None}

    def _waiting_row(self, symbol: str, price: dict | None, now: dt.datetime, config: dict) -> dict:
        day, today, clock = self._view_day(now), now.date(), now.time()
        why_not = self._choices(day, now, config).get(symbol)
        fact = self._ranking(day)["facts"].get(symbol)
        if not fact:
            return {"action": NO_TRADE, "reason": "No longer among the strongest stocks"}
        if why_not:
            return {"action": WAIT if why_not.startswith(("Next in line", "Waiting")) else NO_TRADE, "reason": why_not}
        if day == today and market_status(now)["phase"] == "open" and clock >= BUY_FROM and (
                not price or price["stale"] or price["as_of"].date() < today):
            return {"action": STALE, "reason": "No price from today yet" if not price or not price["stale"]
                    else self._old_price().capitalize()}
        if day == today and clock >= BUY_TO:
            return {"action": WAIT, "reason": "No new buys after 15:00. The next list is ready after 15:45"}
        p = sr.levels(fact["close"], fact["atr"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        until, confirmed = sr.days_later(day, sr.HOLD_DAYS)
        when = "today" if day == today else f"on {_day(day)}"
        return {"action": WAIT, "level": fact["close"], "stop": p["stop"], "target": p["target"], "qty": qty,
                "exit_by": until, "exit_by_confirmed": confirmed, "estimate": True,
                "max_loss": self._max_loss(p["entry"], p["stop"], qty),
                "reason": f"Planned: a buy signal can come after 09:30 {when}, "
                          f"if the price stays near {inr(fact['close'])}"}

    def _past(self, symbol: str, config: dict) -> dict:
        return {"live": None, "replay": None}                  # the record is for all stocks together

    def _update_replay(self) -> None:
        """What these rules would have done over the last years. Worked out again only when something changed."""
        try:
            config = load_config()
        except ValueError:                                     # shown on screen by refresh()
            return
        index = self._daily.get(INDEX)
        if not index or self._facts.get(INDEX) is None or not self.desk.results:
            return
        limits = (config[k] for k in ("capital_inr", "max_risk_pct_per_trade", "max_position_pct"))
        key = (index[-1]["date"], index[-1]["close"], len(self._facts), self.desk.checked, *limits)
        if self._replay[0] == key:
            return
        with self._lock:
            daily = {s: self._daily[s] for s in self.stocks if s in self._daily}
            facts = dict(self._facts)
        found = sr.replay(daily, facts, index, self._industry, self.desk.results, config)
        self._replay = (key, found and {k: v for k, v in found.items() if k != "list"})

    def view(self) -> dict:
        with self._lock:
            now = self.provider.now()
            day = self._view_day(now)
            ranking = self._ranking(day)
            error = self.error or self._setup_error
            out = {"enabled": True, "reason": None, "error": error, "loading": not self._facts and not error,
                   "rows": [], "day": day, "index_up": ranking["index_up"], "ready": ranking["ready"],
                   "waiting": ranking["waiting"],
                   "company_error": "; ".join(self.desk.errors.values()) or None,
                   "missing": [s for s in ranking["missing"] if s != INDEX] if ranking["ready"] else [],
                   "list_date": nifty100.AS_OF, "stocks": len(self.stocks), "places": sr.PLACES,
                   "replay": self._replay[1], "alerts": self.store.alerts(), "trades": self._my_trades(now),
                   "record": self._signal_record()}
            try:
                config = load_config()
                rows = [self._row(s, now, config) for s in self._symbols()]
            except ValueError as e:                            # config.json is broken
                return {**out, "error": str(e)}
            out["capital"] = float(config["capital_inr"])
            out["rows"] = sorted(rows, key=lambda r: (URGENCY[r["action"]], r["rank"] or 999))
            return out

    def company(self, symbol: str) -> dict:
        with self._lock:
            if symbol not in self._symbols():
                raise UserError(f"{symbol} is not on the short-term list")
            now = self.provider.now()
            price = self._price(symbol, now)
            day, value = self._view_day(now), price and price["value"]
            return {**self.desk.details(symbol, day), "checks": self._checks(symbol, day, value)}

    def _checks(self, symbol: str, day: dt.date, price: float | None) -> list[dict]:
        return [*self.desk.checks(symbol, day, price),
                cc.industry(self._industry.get(symbol), self._ranking(day)["strong"])]

    # ================================================================ buttons
    def _planned(self, symbol: str, signal_id: int | None, day: dt.date) -> dict:
        if not signal_id:
            raise UserError(f"There is no short-term signal for {symbol} to record this under")
        return super()._planned(symbol, signal_id, day)

    def bought(self, symbol: str, price: float, qty: int, when: dt.datetime, signal_id: int | None = None,
               save: bool = False) -> dict:
        out = super().bought(symbol, price, qty, when, signal_id, save)
        return {**out, "stop_order": stop_order(out["stop"])}
