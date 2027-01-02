"""The Intraday screen: its own rules, signals, trades and record, on the swing engine's prices.

It never fetches prices by itself. The swing engine asks for one batch a minute and calls `_process` here afterwards.
A stock checked by name joins that batch for the rest of the session, with the same rules, signals and alerts as the
watchlist. Only its exchange filings can stop a signal; the factors of `intraday_factors` inform.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from shared import symbols as sym
from shared.charges_calc import breakeven_sell, inr
from shared.india_constants import IST, MARKET_CLOSE, MARKET_OPEN
from shared.market_calendar import is_trading_day, next_trading_day, previous_trading_day
from shared.workspace import home, load_config, read_json, write_json

from . import feeds, midcap150, nifty100, rules
from . import intraday_checks as checks
from . import intraday_factors as factors
from . import intraday_rules as ir
from .engine import (BUY, EXIT, FRESH, HOLD, MISSED, NO_TRADE, SELL, STALE, TOO_EXPENSIVE, URGENCY, WAIT, Engine, UserError,
                     _day, _hm, _summary)
from .providers import ProviderError
from .store import Store

BUY_WITHIN = dt.timedelta(minutes=10)        # after 10:15; later entries are chasing
HOUR_LATE = dt.time(10, 20)                  # the first hour's last candle has arrived by here
SELL_FROM = dt.time(15, 0)                   # my own trades: ask a little before 15:05, selling takes time
RESULTS_RETRY = 1800                         # seconds
RESULTS_KEPT = 7                             # days a results date is trusted when Yahoo cannot be asked
REMIND_STOP = dt.timedelta(minutes=2)
SPLIT = "Share split or bonus: the saved levels no longer apply"
INDEX, VIX = "NIFTY", "INDIAVIX"
MAX_CHECKED = 10                             # stocks followed besides the watchlist
MAX_CHOICES = 8
NEWS_EVERY, NEWS_KEPT = dt.timedelta(minutes=30), dt.timedelta(days=3)
LAST_CANDLE = dt.time(15, 20)                # a finished day has a 5-minute candle from here or later
TITLES = {SELL: "Sell now in Groww", BUY: "Buy now", EXIT: "This signal is over. Do not buy", WAIT: "Wait. Do not buy yet",
          STALE: "Wait for fresh prices", NO_TRADE: "Do not buy", MISSED: "Too late. Do not buy"}


def _feed(name: str) -> property:
    return property(lambda self: getattr(self.feed, name))


class IntradayEngine(Engine):
    segment = "intraday"
    max_age = FRESH
    hold_text = "Signal open, but don't buy."

    _five, _minute, _daily, _five_at = _feed("_five"), _feed("_minute"), _feed("_daily"), _feed("_five_at")
    _daily_errors, _five_errors, error = _feed("_daily_errors"), _feed("_five_errors"), _feed("error")

    def __init__(self, feed: Engine, store: Store, get=feeds._get):
        self.feed, self.store = feed, store
        self.provider, self._lock = feed.provider, feed._lock
        self._replays: dict[tuple, dict] = {}
        self._stores = feed._stores = [feed.store, store]      # both screens spend the same capital
        self._spreads: dict[int, dict] = {}                    # signal id: the latest buy-sell gap check
        self._results_tried: tuple = (None, 0.0)               # (day, clock) of the last request
        self._results: dict[str, dict] = self._load_results()  # {symbol: {"checked": date, "dates": [date]}}
        self._companies = {**midcap150.STOCKS, **{s: name for s, (name, _) in nifty100.STOCKS.items()}}
        self._get, self._reading = get, threading.Lock()       # one reading of the news at a time
        self._news: dict[str, dict] = {}                       # {symbol: {"at", "filings", "news", "problems"}}
        feed.intraday = self

    def refresh(self) -> bool:
        return self.feed.refresh()

    def set_watchlist(self, items) -> list[str]:
        return self.feed.set_watchlist(items)

    # ================================================================ stocks checked by name
    def _checked(self, today: dt.date) -> dict[str, dict]:
        """{symbol: {"name", "at", "until"}}, each followed until the session it was checked for is over."""
        saved = json.loads(self.store.meta("checked") or "{}")
        return {s: c for s, c in saved.items() if c["until"] >= today.isoformat()}

    def _symbols(self) -> list[str]:
        own = super()._symbols()
        return own + [s for s in self._checked(self.provider.now().date()) if s not in own]

    def also_needed(self) -> list[str]:
        """Besides the swing list: what is followed here, and the market itself once a stock was checked."""
        found = self._checked(self.provider.now().date())
        return [*self.store.tracked_symbols(), *(s for s in found if s not in self.store.tracked_symbols()),
                *(s for s in (INDEX, VIX) if found and s in self._daily)]

    def _find(self, text: str) -> dict[str, str]:
        """{symbol: company}: one when the name is clear, more when I have to choose."""
        text = " ".join(str(text or "").split())[:60]
        if not text:
            raise UserError("Type a stock name or its NSE symbol")
        names = dict(self._companies)
        try:
            symbol, exchange = sym.parse(text.replace(" ", ""))
        except sym.SymbolError:
            symbol, exchange = None, "NSE"
        if exchange != "NSE":
            raise UserError("Only NSE stocks can be checked")
        names.update({s: c["name"] for s, c in self._checked(self.provider.now().date()).items()})
        if symbol in names:
            return {symbol: names[symbol]}
        followed = {symbol: symbol} if symbol in self._symbols() else {}     # good enough when no name can be found
        known = feeds.name_patterns(nifty100.STOCKS)
        found = {s: n for s, n in names.items()
                 if text.lower() in n.lower() or (s in known and re.search(known[s].pattern, text, re.I))}
        try:
            found = {**{s: re.sub(r"\s+(limited|ltd\.?)$", "", n, flags=re.I)
                        for s, n in self.provider.find(text).items()}, **found}
        except ProviderError as e:
            if not found and not followed:
                raise UserError(f"Could not look up this name. {e}") from e
        if symbol in found or followed:
            return {symbol: found.get(symbol, symbol)}
        if not found:
            raise UserError(f"No NSE stock found for “{text}”. Try its symbol, as Groww shows it")
        close = {s: n for s, n in found.items() if n.lower().startswith(text.lower())}
        return close if len(close) == 1 else dict(list(found.items())[:MAX_CHOICES])

    def check(self, text: str) -> dict:
        """Follow one stock for this session: {"symbol"}, or {"choices"} when several companies fit the name."""
        found = self._find(text)
        if len(found) > 1:
            return {"choices": [{"symbol": s, "name": n} for s, n in found.items()]}
        (symbol, name), = found.items()
        now = self.provider.now()
        if symbol not in self._checked(now.date()) and len(self._checked(now.date())) >= MAX_CHECKED:
            raise UserError(f"You are following {MAX_CHECKED} checked stocks. Remove one first")
        self._first_daily(symbol, now)
        with self._lock:
            mine = self._checked(now.date())
            first = mine.get(symbol, {"at": now.isoformat()})["at"]
            mine[symbol] = {"name": name, "at": first, "until": self._session(now).isoformat()}
            self.store.set_meta("checked", json.dumps(mine))
            self._results_tried = (None, 0.0)
        self._read_news(now)                                   # before prices: a serious filing stops a signal
        self.feed.fetch_soon()
        self.refresh()
        return {"symbol": symbol}

    def uncheck(self, symbol: str) -> None:
        with self._lock:
            mine = self._checked(self.provider.now().date())
            mine.pop(symbol, None)
            self.store.set_meta("checked", json.dumps(mine))
            self._news.pop(symbol, None)

    def _missed(self, symbol: str, entry: dt.datetime) -> bool:
        """Whether a signal was over before I asked about the stock. It is not one of the app's signals: people look
        up stocks that have already moved, so counting those would flatter the app's record."""
        mine = self._checked(entry.date()).get(symbol)
        return bool(mine) and symbol not in super()._symbols() and \
            dt.datetime.fromisoformat(mine["at"]) - entry > BUY_WITHIN

    def _first_daily(self, symbol: str, now: dt.datetime) -> None:
        """Daily prices before anything is saved, so a name without prices never joins the batch that all stocks share."""
        with self.feed._fetching:
            need = [s for s in (symbol, INDEX, VIX) if s not in self._daily]
            if not need:
                return
            try:
                bars, _ = self.provider.daily(need)
            except ProviderError as e:
                raise UserError(f"No prices for {symbol} right now. {e}") from e
            if symbol in need and symbol not in bars:
                raise UserError(f"Yahoo has no prices for {symbol}")
            self.feed._keep_daily(bars, now)

    def _news_due(self, stocks: dict, now: dt.datetime) -> bool:
        return any(s not in self._news or now - self._news[s]["at"] >= NEWS_EVERY for s in stocks)

    def _read_news(self, now: dt.datetime) -> None:
        """Filings and headlines of the checked stocks, twice an hour. Never in the price loop itself, because a
        newspaper can take many seconds to answer."""
        with self._reading:
            stocks = {s: (c["name"], "") for s, c in self._checked(now.date()).items()}
            if not self._news_due(stocks, now):
                return
            with ThreadPoolExecutor(2) as pool:
                filed, papers = pool.submit(feeds.filings, stocks, self._get), pool.submit(feeds.headlines, stocks, self._get)
                news, problems = papers.result()
                try:
                    filings, known = filed.result(), True
                except feeds.FeedError as e:
                    filings, known = {}, False
                    problems = [str(e), *problems]
            with self._lock:
                for s in stocks:
                    old = self._news.get(s, {"filings": [], "news": [], "known": False})
                    self._news[s] = {"at": now, "known": known or old["known"], "problems": problems,
                                     "filings": self._merged(old["filings"], filings.get(s, [])),
                                     "news": self._merged(old["news"], news.get(s, []))}

    @staticmethod
    def _merged(*lists: list[dict]) -> list[dict]:
        by_link = {(i["link"], i["title"]): i for items in lists for i in items}
        return sorted(by_link.values(), key=lambda i: i["time"], reverse=True)

    def _filed(self, symbol: str, day: dt.date) -> list[dict]:
        """Filings since the last session: read here, and by the Short term tab when it covers the stock."""
        desk = self.feed.short.desk.filings.get(symbol, []) if self.feed.short else []
        return [f for f in self._merged(self._news[symbol]["filings"], desk)
                if f["time"].date() >= previous_trading_day(day)]

    def analysis(self, symbol: str) -> dict:
        """When to buy and sell one checked stock, and everything known about it today."""
        now = self.provider.now()
        if symbol not in self._checked(now.date()):
            raise UserError("Check this stock first")
        if symbol not in self._news:                           # the app was started again
            self._read_news(now)
        with self._lock:
            found = self._checked(now.date()).get(symbol)
            if not found or symbol not in self._news:          # removed in the meantime
                raise UserError("Check this stock first")
            row, day, known = self._row(symbol, now, load_config()), self._session(now), self._news[symbol]
            daily = self._daily_before(symbol, day)
            done = self._completed(symbol, day) if day == now.date() else []
            vix = self._latest(VIX)
            title = TITLES.get(row["action"]) or ("You own it. Keep holding" if row["trade_id"] else "Do not buy now")
            return {
                "symbol": symbol, "name": found["name"], "day": day, "action": row["action"], "title": title,
                "reason": row["reason"], "buy": self._when_to_buy(row), "exits": self._when_to_sell(row),
                "checks": row["checks"], "prices": factors.prices(done, daily),
                "factors": factors.everything(done, self._five.get(symbol, []), daily, self._completed(INDEX, day),
                                              self._daily_before(INDEX, day), self._daily_before(VIX, day),
                                              vix["close"] if vix and vix["t"].date() == now.date() else None),
                "news": [n for n in self._merged(known["news"], self._filed(symbol, day))
                         if now - n["time"] <= NEWS_KEPT][:8], "problems": known["problems"],
                "tested": factors.TESTED}

    def _when_to_buy(self, row: dict) -> str | None:
        if row["card"]:
            until = row["entry_time"] + BUY_WITHIN
            return (f"Buy {row['qty']} shares now, at {inr(row['card']['max_price'])} or less. This signal ends at "
                    f"{_hm(until)}. After that, or above that price, leave it.")
        if row["estimate"]:
            return (f"Decide at 10:15, not before, and only if the app then shows BUY SIGNAL. At 10:15 the price must be "
                    f"above {inr(row['level'])} (its highest price of 20 days) and near the morning's high, on at least "
                    f"{ir.VOLUME_TIMES:.0f} times the usual volume. You then have 10 minutes. Otherwise there is no trade "
                    "in it that day. Most days end that way.")
        return None

    def _when_to_sell(self, row: dict) -> list[dict]:
        """Whichever comes first. Before a signal these are estimates, from a purchase at the buy level."""
        if not row["stop"] or not row["qty"] or not row["max_loss"] or row["action"] in (EXIT, NO_TRADE):
            return []
        paid, qty, order = row["entry"] or row["level"], row["qty"], row["stop_order"]
        even = rules.r2(breakeven_sell("intraday", paid, qty))
        win = [{"name": "Target", "price": row["target"], "text":
                f"Sell here for about {inr(row['target_profit']['total'])} profit after charges"}] if row["target"] else []
        return [*win,
                {"name": "Stop-loss", "price": row["stop"], "text":
                 f"Sell here and lose about {inr(row['max_loss']['total'])} with charges. Place this order right after "
                 f"you buy: trigger {inr(order['trigger'])}, limit {inr(order['limit'])}"},
                {"name": "15:05", "price": None, "text": "Sell at the market price if neither was reached"},
                {"name": "Break-even", "price": even, "text":
                 f"Charges are about {inr(rules.result(paid, even, qty, row['stop'], dt.date.min, dt.date.min)['charges'])}, "
                 "so a sale below this price loses money"}]

    # ================================================================ candles
    def _daily_before(self, symbol: str, day: dt.date) -> list[dict] | None:
        """Yahoo can leave out the last session's daily candle for many stocks (29 of the NIFTY 100 on 31 Dec 2026).
        That session's 5-minute candles, when complete, then stand in for it."""
        rows = super()._daily_before(symbol, day)
        need = previous_trading_day(day)
        old = [b for b in self._daily.get(symbol, []) if b["date"] < need]
        if rows or not old or old[-1]["date"] < previous_trading_day(need):
            return rows
        bars = [c for c in self._five.get(symbol, []) if c["t"].date() == need]
        whole = bars and bars[0]["t"].time() == MARKET_OPEN and bars[-1]["t"].time() >= LAST_CANDLE
        return [*old, rules.day_from_five(bars)] if whole else None

    def _latest(self, symbol: str) -> dict | None:
        ones, fives = self._minute.get(symbol), self._five.get(symbol)
        if ones and (not fives or ones[-1]["t"] >= fives[-1]["t"]):
            return ones[-1]
        return fives[-1] if fives else None

    def _completed(self, symbol: str, day: dt.date) -> list[dict]:
        """5-minute candles of `day` that a later candle has followed, so they can no longer change."""
        return [c for c in self._five.get(symbol, [])[:-1] if c["t"].date() == day]

    def _day_candles(self, symbol: str, day: dt.date) -> list[dict]:
        """The finest candles held for that day: 1-minute if possible, else 5-minute."""
        ones = [c for c in self._minute.get(symbol, []) if c["t"].date() == day]
        return ones or [c for c in self._five.get(symbol, []) if c["t"].date() == day]

    # ================================================================ safety checks
    def _results_path(self):
        return home() / "cache" / f"live_signals_results_{self.provider.name}.json"

    def _load_results(self) -> dict[str, dict]:
        try:
            return {s: {"checked": dt.date.fromisoformat(r["checked"]),
                        "dates": [dt.date.fromisoformat(d) for d in r["dates"]]}
                    for s, r in read_json(self._results_path(), {}).items()}
        except (ValueError, KeyError, TypeError, AttributeError):       # unreadable cache: ask again
            return {}

    def before_signals(self, now: dt.datetime) -> None:
        """Results dates, once a day. A failure is not fatal: the check then says "not known"."""
        today, mine = now.date(), self._checked(now.date())
        with self._lock:
            self._news = {s: n for s, n in self._news.items() if s in mine}
        if self._news_due(mine, now) and not self._reading.locked():
            threading.Thread(target=self._read_news, args=(now,), daemon=True).start()
        due = [s for s in self._symbols() if s not in self._results or self._results[s]["checked"] != today]
        day, clock = self._results_tried
        if not due or (day == today and self.feed._clock() - clock < RESULTS_RETRY):
            return
        self._results_tried = (today, self.feed._clock())
        try:
            found, _ = self.provider.results_dates(due)
        except ProviderError:
            return
        with self._lock:
            for s, dates in found.items():
                old = self._results.get(s, {"dates": []})["dates"]     # Yahoo can drop a date once it has passed
                keep = {d for d in old if today - dt.timedelta(days=10) <= d < today}
                self._results[s] = {"checked": today, "dates": sorted(keep | set(dates))}
        write_json(self._results_path(), {s: {"checked": r["checked"].isoformat(),
                                              "dates": [d.isoformat() for d in r["dates"]]}
                                          for s, r in self._results.items()})

    def after_signals(self, now: dt.datetime) -> None:
        """The buy-sell gap of stocks with a signal I could act on now; only then is the alert sent."""
        with self._lock:
            live = [sig for s in self._symbols() if (sig := self.store.open_signal(s))
                    and not self.store.open_trade(s) and Engine._buy_block(self, sig, now) is None]
        for sig in live:
            try:
                quote = self.provider.quote(sig["symbol"])
            except ProviderError:
                quote = None
            with self._lock:
                self._spreads[sig["id"]] = checks.spread(quote)
                self._announce_buy(sig["symbol"], now)

    def _dates(self, symbol: str, day: dt.date) -> list[dt.date] | None:
        known = self._results.get(symbol)
        return known["dates"] if known and abs((day - known["checked"]).days) <= RESULTS_KEPT else None

    def _checks(self, symbol: str, day: dt.date, config: dict) -> list[dict]:
        first = next((c for c in self._five.get(symbol, []) if c["t"].date() == day), None)
        out = [self._size(symbol), *checks.for_day(day, self._daily_before(symbol, day), first and first["open"],
                                                   self._dates(symbol, day), config)]
        if symbol in self._news:
            out.append(checks.filing(next((f for f in self._filed(symbol, day) if f["serious"]), None),
                                     self._news[symbol]["known"]))
        return out

    def _size(self, symbol: str) -> dict:
        return checks.size(symbol in self._companies)

    def _scan(self, symbol: str, day: dt.date) -> dict:
        volumes = ir.hour_volumes(self._five.get(symbol, []))
        return ir.scan(self._completed(symbol, day), ir.usual_volume(volumes, day), self._daily_before(symbol, day))

    def _today(self, now: dt.datetime, config: dict) -> dict:
        """My intraday trades today against the daily limits. Open ones count at the latest price."""
        most, limit = ir.daily_limits(config)
        trades = [t for t in self.store.trades() if t["buy_time"].date() == now.date()]
        net = 0.0
        for t in trades:
            price = {"value": t["sell_price"]} if t["sell_time"] else self._price(t["symbol"], now)
            net += self._trade_result(t, price["value"], t["sell_time"] or now)["net"] if price else 0.0
        stop = None
        if len(trades) >= most:
            stop = f"You have made {len(trades)} intraday trades today, your daily limit"
        if net <= -limit:
            stop = f"You are down {inr(-net)} today, past your daily limit of {inr(limit)}"
        return {"trades": len(trades), "max_trades": most, "net": rules.r2(net), "loss_limit": limit, "stop": stop}

    # ================================================================ signals and trades
    def _detect(self, symbol: str, now: dt.datetime, config: dict) -> None:
        today = now.date()
        if not is_trading_day(today) or self.store.open_signal(symbol):
            return
        found = self._scan(symbol, today)
        if not found["entry"] or self._missed(symbol, found["entry"]["t"]) \
                or checks.failed(self._checks(symbol, today, config)):
            return
        hit = found["entry"]
        p = ir.levels(hit["price"], found["move"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        if qty == 0:
            return
        daily = self._daily_before(symbol, today)
        ref = daily[-1] if daily else {"date": today, "close": p["entry"]}
        new = self.store.add_signal({           # ignored when this stock already had its signal today
            "symbol": symbol, "entry_date": today, "entry_time": hit["t"], "detected_at": now,
            "level": found["level"], "atr": found["move"], **p, "qty": qty, "exit_by": today,
            "exit_by_confirmed": 1, "ref_date": ref["date"], "ref_close": ref["close"]})
        if new:
            self._follow_signal(self.store.signal(new), now)

    def _follow_signal(self, sig: dict, now: dt.datetime) -> None:
        day, s = sig["entry_date"], sig["symbol"]
        if now.date() > day and self._rescaled(sig):
            self.store.update_signal(sig["id"], status="VOID", exit_detected=now, exit_reason=SPLIT)
            return
        after = [c for c in self._day_candles(s, day) if c["t"] >= sig["entry_time"]]
        hit = ir.day_exit(after, sig["stop"], sig["target"])
        if hit:
            self.store.update_signal(sig["id"], status="CLOSED", exit_time=hit["t"], exit_price=hit["price"],
                                     exit_reason=hit["reason"], exit_detected=now)
        elif self._five.get(s) and self._five[s][-1]["t"].date() > day:
            self.store.update_signal(sig["id"], status="VOID", exit_detected=now,
                                     exit_reason="The app was off, and prices for the rest of that day are missing")

    def _follow_trade(self, tr: dict, now: dt.datetime) -> None:
        if tr["alert_reason"]:
            return
        s, day, bought = tr["symbol"], tr["buy_time"].date(), tr["buy_time"]
        candles = self._day_candles(s, day)
        after = [c for c in candles if c["t"] > bought]
        if after and len(after) < len(candles):
            # Of the candle I bought in, only the close is surely after the purchase.
            c = candles[len(candles) - len(after) - 1]
            after.insert(0, {**c, "open": c["close"], "high": c["close"], "low": c["close"]})
        split = now.date() > day and self._rescaled(tr)
        hit = None if split else ir.day_exit(after, tr["stop"], tr["target"])
        if (not hit or hit["reason"] == rules.TIME) and now >= dt.datetime.combine(day, SELL_FROM, IST):
            last = candles[-1] if candles else {"t": now, "close": None}
            hit = {"reason": rules.TIME, "t": last["t"], "price": last["close"]}
        if not hit:
            if now - tr["recorded_at"] >= REMIND_STOP and not self._stop_confirmed(tr):
                o = ir.stop_order(tr["stop"])
                self.store.add_alert(self._alert_key("stop", tr), now, "CHECK", s, f"Place your stop-loss: {s}",
                                     f"Trigger {inr(o['trigger'])}, limit {inr(o['limit'])}. "
                                     "Then click “Stop-loss placed” on the Intraday tab.")
            return
        if now.date() > day:
            note = "Groww closes intraday positions itself that day. Record the price it sold at."
        elif now.time() >= MARKET_CLOSE:
            note = "The market has closed. Check in Groww what price it was sold at."
        elif now.time() >= ir.EXIT_AT:
            note = "It is past 15:05. Sell now: Groww charges extra when it closes the position for you."
        else:
            note = "Sell before 15:05 today." if hit["reason"] == rules.TIME else "Sell now."
        self._alert_sell(tr, hit, note, now)

    # ================================================================ freshness
    def _too_late(self, sig: dict, now: dt.datetime) -> str | None:
        return "More than 10 minutes since the decision at 10:15" if now - sig["entry_time"] > BUY_WITHIN else None

    def _buy_block(self, sig: dict, now: dt.datetime) -> str | None:
        block = super()._buy_block(sig, now) or self._today(now, load_config())["stop"]
        if block:
            return block
        gap = self._spreads.get(sig["id"])
        if not gap:
            return "Checking the gap between the buy and sell price"
        return f"The gap between the buy and sell price is too wide: {gap['text']}" if gap["ok"] is False else None

    # ================================================================ the screen
    def _row(self, symbol: str, now: dt.datetime, config: dict) -> dict:
        row = {"estimate": False, **super()._row(symbol, now, config)}
        paid, profit = row["entry"] or row["level"], None
        if paid and row["target"] and row["qty"]:
            r = rules.result(paid, row["target"], row["qty"], row["stop"], now.date(), now.date())
            profit = {"total": r["net"], "charges": r["charges"]}
        day = self._session(now)
        shown = self._checks(symbol, day, config)
        if row["signal_id"] in self._spreads:
            shown.append(self._spreads[row["signal_id"]])
        return {**row, "target_profit": profit, "checks": shown,
                "stop_order": ir.stop_order(row["stop"]) if row["stop"] else None}

    @staticmethod
    def _session(now: dt.datetime) -> dt.date:
        today = now.date()
        return today if is_trading_day(today) and now.time() < MARKET_CLOSE else next_trading_day(today)

    def _stop_confirmed(self, tr: dict) -> bool:
        return self.store.meta(f"stop:{tr['id']}") == tr["recorded_at"].isoformat()

    def _trade_row(self, tr: dict, price: dict | None) -> dict:
        out = super()._trade_row(tr, price)
        if out["action"] != HOLD or self._stop_confirmed(tr):
            return out
        o = ir.stop_order(tr["stop"])
        return {**out, "stop_needed": True, "reason": f"You own {tr['qty']}. Place the stop-loss in Groww now: trigger "
                                                      f"{inr(o['trigger'])}, limit {inr(o['limit'])}."}

    def _waiting_row(self, symbol: str, price: dict | None, now: dt.datetime, config: dict) -> dict:
        today, day = now.date(), self._session(now)
        shown = self._checks(symbol, day, config) if day == today else \
            [self._size(symbol), checks.event_day(day), checks.results_day(self._dates(symbol, day), day)]
        if bad := checks.failed(shown):
            when = "today" if day == today else f"on {_day(day)}"
            return {"action": NO_TRADE, "reason": f"{bad['name']}: {bad['text']}. No intraday trade in it {when}"}
        found = self._scan(symbol, day) if day == today else ir.scan([], None, self._daily_before(symbol, day))
        out = {"level": found["level"]}
        if found["level"] is None:
            return {**out, "action": STALE, "reason": self._daily_problem(symbol, day)}
        if found["problem"]:                                   # final for the day, however old the price is now
            return {**out, "action": NO_TRADE, "reason": f"At 10:15 {found['problem']}. No intraday trade in it today"}
        if day == today and now.time() >= MARKET_OPEN and (not price or price["as_of"].date() < today):
            return {**out, "action": STALE, "reason": "No price from today yet"}
        if day == today and price and price["stale"]:
            return {**out, "action": STALE, "reason": self._old_price().capitalize()}
        if found["entry"] and self._missed(symbol, found["entry"]["t"]):
            return {**out, "action": MISSED, "entry_time": found["entry"]["t"], "reason":
                    f"It passed every test at 10:15, at {inr(found['entry']['price'])}, before you checked it. "
                    "A stock gets one intraday trade a day, so do not chase it"}
        p = ir.levels(found["entry"]["price"] if found["entry"] else found["level"], found["move"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        if qty == 0:
            return {**out, "action": NO_TRADE, "reason": TOO_EXPENSIVE}
        if day == today and now.time() >= HOUR_LATE and not found["hour"]:
            return {**out, "action": STALE, "reason": "Prices for 09:15 to 10:15 are incomplete, so it cannot be judged today"}
        when = "at 10:15" if day == today else f"at 10:15 on {_day(day)}"
        away = (found["level"] / price["value"] - 1) * 100 if price else 0
        far = f", which is {away:.1f}% higher than now" if away > 0 else ""
        usual = found["move"] / price["value"] * 100 if price else 0
        rare = f". A trade is unlikely: it usually moves {usual:.1f}% in a whole day" if away > usual else ""
        return {**out, "action": WAIT, "stop": p["stop"], "target": p["target"], "qty": qty, "exit_by": day,
                "max_loss": self._max_loss(p["entry"], p["stop"], qty), "estimate": True, "reason":
                f"The decision comes {when}. Buy only if the price is then above {inr(found['level'])}{far}, on at least "
                f"{ir.VOLUME_TIMES:.0f} times the usual volume{rare}"}

    def _past(self, symbol: str, config: dict) -> dict:
        """The app's own closed intraday signals, and a replay of the rules on about 55 days of candles."""
        live = _summary([self._signal_result(s) for s in self.store.signals()
                         if s["symbol"] == symbol and s["status"] == "CLOSED"])
        found = self._replayed(symbol, config)
        return {"live": live, "replay": found and {**ir.total(found["trades"]), "sessions": found["sessions"]}}

    def _replayed(self, symbol: str, config: dict) -> dict | None:
        five, daily = self._five.get(symbol), self._daily.get(symbol)
        if not five or not daily or symbol not in self.feed._covered:
            return None
        last, dates = five[-1]["t"], tuple(self._dates(symbol, five[-1]["t"].date()) or ())
        key = (symbol, five[0]["t"], last.date(), last.time() >= ir.EXIT_AT, daily[-1]["date"], daily[-1]["close"],
               dates, config["capital_inr"], config["max_risk_pct_per_trade"], config["max_position_pct"],
               config["mis_min_traded_value_cr"])
        if key not in self._replays:
            self._replays = {k: v for k, v in self._replays.items() if k[0] != symbol}
            self._replays[key] = ir.past_trades(five, daily, list(dates), config)
        return self._replays[key]

    def view(self, now: dt.datetime) -> dict:
        mine = [{"symbol": s, "name": c["name"]} for s, c in self._checked(now.date()).items()]
        return {"enabled": True, "reason": None, "checked": mine, "rows": [], "replay": None, "today": None, "event": None,
                "tested": factors.TESTED,
                "alerts": self.store.alerts(), "trades": self._my_trades(now), "record": self._signal_record()}

    def signals_view(self, now: dt.datetime, config: dict) -> dict:
        symbols = self._symbols()
        rows = [self._row(s, now, config) for s in symbols]
        past = [p for s in symbols if (p := self._replayed(s, config))]
        kept = ir.within_daily_limits([t for p in past for t in p["trades"]], config)
        replay = {**ir.total(kept), "stocks": len(past), "sessions": max((p["sessions"] for p in past), default=0)}
        event = checks.event_day(self._session(now))
        return {"rows": sorted(rows, key=lambda r: URGENCY[r["action"]]), "replay": replay if past else None,
                "today": self._today(now, config), "event": None if event["ok"] else event["text"]}

    # ================================================================ buttons
    def _planned(self, symbol: str, signal_id: int | None, day: dt.date) -> dict:
        sig = self.store.signal(signal_id) if signal_id else None
        if not sig or sig["symbol"] != symbol:
            raise UserError(f"There is no intraday signal for {symbol} to record this under")
        if any(t["signal_id"] == sig["id"] for t in self.store.trades()):
            raise UserError(f"You already recorded a trade for this {symbol} signal")
        if day != sig["entry_date"]:
            raise UserError(f"This signal was only for {_day(sig['entry_date'])}")
        return {**sig, "signal_id": sig["id"]}

    def bought(self, symbol: str, price: float, qty: int, when: dt.datetime, signal_id: int | None = None,
               save: bool = False) -> dict:
        with self._lock:
            stop = self._today(self.provider.now(), load_config())["stop"]
            out = super().bought(symbol, price, qty, when, signal_id, save)
        return {**out, "stop_order": ir.stop_order(out["stop"]),
                "warnings": [*([f"{stop}. This trade goes past it."] if stop else []), *out["warnings"]]}

    def stop_placed(self, trade_id: int) -> None:
        with self._lock:
            tr = self.store.trade(trade_id)
            if not tr or tr["sell_time"]:
                raise UserError("That trade is not open")
            self.store.set_meta(f"stop:{trade_id}", tr["recorded_at"].isoformat())
