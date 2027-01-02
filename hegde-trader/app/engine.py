"""Fetches prices, records signals once, follows my trades, and describes the screen.

`refresh()` is the only place that asks the provider for prices. `state()` reads what is already
here, so prices keep ageing on screen (and go stale) when the provider fails.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

from shared.charges_calc import inr
from shared.india_constants import IST, MARKET_CLOSE, MARKET_OPEN
from shared.market_calendar import is_trading_day, market_status, next_trading_day, previous_trading_day
from shared.workspace import home, load_config, read_json, write_json

from . import rules, settings
from .providers import Provider, ProviderError, RateLimited
from .store import Store

MAX_AGE = dt.timedelta(minutes=20)           # swing: older than this in market hours is STALE
FRESH = dt.timedelta(minutes=2)
BUY_WINDOW = dt.timedelta(minutes=15)
# Since 7 Dec 2026 F&O stocks trade until 15:30, then an auction sets the official close by about 15:45.
DAY_DONE = dt.time(15, 45)                   # today's daily candle counts as complete from here
DAY_FINAL = dt.time(16, 15)                  # and is fetched once more here, after the auction has settled
FEED_DONE = dt.time(15, 55)                  # the last 5-minute candles have arrived by here
BACKOFF_START, BACKOFF_MAX = 120, 1800       # seconds, after error 429
DAILY_RETRY = 600
FETCH_SECOND = 10                            # Yahoo's last 1-minute candle is final by this second of a minute
SPLIT_TOLERANCE = 0.05                       # wider than the closing auction's 3% price band

SELL, BUY, EXIT, HOLD, WAIT = "SELL IN GROWW", "BUY SIGNAL", "EXIT", "HOLD", "WAIT"
STALE, MISSED, NO_TRADE = "STALE", "MISSED", "NO TRADE"
URGENCY = {a: i for i, a in enumerate((SELL, BUY, EXIT, HOLD, WAIT, STALE, MISSED, NO_TRADE))}
TOO_EXPENSIVE = "Too expensive for your limits"


class UserError(ValueError):
    """Something the user typed cannot be used. The message is shown as it is."""


def _hm(t: dt.datetime) -> str:
    return t.astimezone(IST).strftime("%H:%M")


def _day(d: dt.date) -> str:
    return f"{d.day} {d:%b %Y}"


class Engine:
    segment = "delivery"                         # which charges the max loss assumes
    hold_text = "Signal open, don't enter late."
    max_age = MAX_AGE
    short = None                                 # a ShortTermEngine attaches itself here

    def __init__(self, provider: Provider, store: Store, clock=time.monotonic, interval: float | None = None):
        self.provider, self.store, self._clock = provider, store, clock
        self.interval = interval if interval is not None else (5 if provider.demo else 60)
        self._lock = threading.RLock()       # guards everything below
        self._fetching = threading.Lock()    # one fetch at a time, without blocking the screen
        self._daily: dict[str, list[dict]] = {}
        self._daily_key: dict[str, str] = {}
        self._daily_tried: dict[str, float] = {}
        self._five: dict[str, list[dict]] = {}
        self._five_at: dt.datetime | None = None
        self._next_try = float("-inf")
        self._backoff = 0
        self._five_tried = float("-inf")
        self.error: str | None = None            # the provider failed
        self._setup_error: str | None = None     # our own files or code failed
        self._daily_errors: dict[str, str] = {}
        self._five_errors: dict[str, str] = {}
        self._replays: dict[tuple, dict] = {}
        self.intraday = None                     # an IntradayEngine attaches itself here and shares these prices
        self._stores = [store]
        self._minute: dict[str, list[dict]] = {}
        self._covered: dict[str, dt.datetime] = {}       # 5-minute history has no gap up to here
        self._history_tried: dict[str, float] = {}
        if provider.demo:
            saved = store.meta("demo_clock")
            provider.load(saved) if saved else store.set_meta("demo_clock", provider.save())
        else:
            self._load_daily_cache()

    @property
    def symbol_errors(self) -> dict[str, str]:
        return {**self._daily_errors, **self._five_errors}

    # ================================================================ fetching
    def watchlist(self) -> list[str]:
        return list(self.provider.symbols) if self.provider.demo else settings.load_watchlist()

    def _symbols(self) -> list[str]:
        """Watchlist first, then anything still open that has left it."""
        listed = self.watchlist()
        return listed + [s for s in self.store.tracked_symbols() if s not in listed]

    @staticmethod
    def _last_complete_day(now: dt.datetime) -> dt.date:
        today = now.date()
        return today if is_trading_day(today) and now.time() >= DAY_DONE else previous_trading_day(today)

    @staticmethod
    def _daily_epoch(now: dt.datetime) -> str:
        """Daily candles are fetched once per calendar day, after the close, and when the close is final."""
        return f"{now.date()}{'+' * ((now.time() >= DAY_DONE) + (now.time() >= DAY_FINAL))}"

    def _daily_due(self, symbols: list[str], now: dt.datetime) -> list[str]:
        key, last = self._daily_epoch(now), self._last_complete_day(now)
        due = []
        for s in symbols:
            have = self._daily.get(s)
            behind = not have or have[-1]["date"] < last
            waited = self._clock() - self._daily_tried.get(s, float("-inf")) >= DAILY_RETRY
            if self._daily_key.get(s) != key or (behind and waited):
                due.append(s)
        return due

    def _five_due(self, symbols: list[str], now: dt.datetime) -> bool:
        if self._five_at is None or any(s not in self._five and s not in self._five_errors for s in symbols):
            return True
        if self._five_errors and self._clock() - self._five_tried >= DAILY_RETRY:
            return True
        if is_trading_day(now.date()) and MARKET_OPEN <= now.time() < FEED_DONE:
            return True
        day = now.date() if is_trading_day(now.date()) and now.time() >= FEED_DONE else previous_trading_day(now.date())
        return self._five_at < dt.datetime.combine(day, FEED_DONE, IST)

    def _five_days(self, now: dt.datetime) -> int:
        """5 trading days normally; everything Yahoo keeps after the app has been off for longer."""
        since = [self._followed_to(x) for x in self._open_records()]
        return 55 if since and (now - min(since)).days > 4 else 5

    @staticmethod
    def _followed_to(rec: dict) -> dt.datetime:
        return rec["checked_through"] or rec.get("entry_time") or rec["buy_time"]

    def _open_records(self) -> list[dict]:
        out = []
        for s in self.store.tracked_symbols():
            out += [r for r in (self.store.open_signal(s), self.store.open_trade(s)) if r]
        return out

    def refresh(self) -> bool:
        """Fetch if a fetch is due, then update signals and trades. True when prices were requested."""
        with self._fetching:
            if self._clock() < self._next_try:
                return False
            now = self.provider.now()
            asked, self._setup_error = False, None
            try:
                symbols = self._symbols()
                if self.intraday:
                    symbols += [s for s in self.intraday.also_needed() if s not in symbols]
                due, five_due = self._daily_due(symbols, now), self._five_due(symbols, now)
                asked = bool(due or five_due)
                self._next_try = self._clock() + (self._pause(now) if asked else min(self.interval, 15))
                if due:
                    for s in due:
                        self._daily_tried[s] = self._clock()
                    bars, errors = self._ask_daily(due)
                    self._daily_errors = {**{s: e for s, e in self._daily_errors.items() if s not in due}, **errors}
                    self._keep_daily(bars, now)
                if five_due:
                    self._five_tried = self._clock()
                    if self.intraday:
                        self._fetch_minutes(symbols, now)
                    else:
                        candles, self._five_errors = self.provider.five_minute(symbols, self._five_days(now))
                        with self._lock:
                            self._five.update(candles)
                    self._five_at = now
                if asked:
                    self.error, self._backoff = None, 0
            except RateLimited as e:
                self._backoff = min(self._backoff * 2 or BACKOFF_START, BACKOFF_MAX)
                self._next_try = self._clock() + self._backoff
                self.error = f"{e} Waiting {self._backoff // 60} min before asking again."
            except ProviderError as e:
                self.error = str(e)
            except ValueError as e:                # config.json or watchlist.json cannot be read
                self._setup_error = str(e)
                return asked
            if self.intraday and asked:
                self.intraday.before_signals(now)
            try:                                   # also after a failure: exit dates still arrive
                with self._lock:
                    self._process(now)
                    if self.intraday:
                        self.intraday._process(now)
                if self.intraday and asked:
                    self.intraday.after_signals(now)
            except ValueError as e:
                self._setup_error = str(e)
            return asked

    def fetch_soon(self) -> None:
        """A stock was just added, so do not wait for the next minute, unless the provider asked us to slow down."""
        with self._fetching:
            if not self._backoff:
                self._next_try = float("-inf")

    def _ask_daily(self, symbols: list[str]) -> tuple[dict[str, list[dict]], dict[str, str]]:
        return self.provider.daily(symbols)

    def _pause(self, now: dt.datetime) -> float:
        """Seconds to the next fetch: a minute, kept in step with FETCH_SECOND when intraday is on."""
        if not self.intraday:
            return self.interval
        late = (now.second + now.microsecond / 1e6 - FETCH_SECOND) % 60
        return 60 - late if late < 5 else 120 - late

    def _fetch_minutes(self, symbols: list[str], now: dt.datetime) -> None:
        """One batch of today's 1-minute candles, joined into 5-minute ones, so both screens share a fetch.

        The 5-minute history before today is asked for once, or again after the app missed a session.
        A signal or trade from an earlier day is not followed across such a gap: its stop may be in it.
        """
        need = dt.datetime.combine(previous_trading_day(now.date()), FEED_DONE, IST)
        live = is_trading_day(now.date()) and now.time() >= MARKET_OPEN
        gap = {s for s in symbols if s not in self._covered or self._covered[s] < need}
        older = {r["symbol"] for r in self._open_records() if self._followed_to(r).date() < now.date()}
        behind = [s for s in symbols if s in gap and (
            s in older or self._clock() - self._history_tried.get(s, float("-inf")) >= DAILY_RETRY)]
        errors: dict[str, str] = {}
        if behind:
            try:
                candles, errors = self.provider.five_minute(behind, 55)
            except RateLimited:
                raise
            except ProviderError as e:             # a bad new stock must not stop everyone's live prices
                if not live:
                    raise
                candles, errors = {}, {s: str(e) for s in behind}
            with self._lock:
                self._five.update(candles)
                self._covered.update(dict.fromkeys(candles, now))
            gap -= set(candles)
        if live:
            minutes, errors = self.provider.one_minute(symbols)
            with self._lock:
                for s, ones in minutes.items():
                    self._minute[s] = ones
                    if s in gap and s in older:
                        errors[s] = "Prices since the app was last open have not arrived, so this is not checked yet"
                        continue
                    slots = {c["t"]: c for c in self._five.get(s, []) + rules.five_from_one(ones)}
                    self._five[s] = [slots[t] for t in sorted(slots)]
                    if s not in gap:
                        self._covered[s] = now
        self._five_errors = errors
        self._history_tried.update(dict.fromkeys(gap & set(behind), self._clock()))

    def _keep_daily(self, bars: dict[str, list[dict]], now: dt.datetime) -> None:
        last, key = self._last_complete_day(now), self._daily_epoch(now)
        with self._lock:
            for s, rows in bars.items():
                done = [b for b in rows if b["date"] <= last]
                if done:
                    self._daily[s], self._daily_key[s] = done, key
        if not self.provider.demo:
            write_json(self._cache_path(), {
                "provider": self.provider.name, "keys": self._daily_key,
                "daily": {s: [[b["date"].isoformat(), b["open"], b["high"], b["low"], b["close"], b["volume"]]
                              for b in rows] for s, rows in self._daily.items()}})

    def _cache_path(self):
        return home() / "cache" / f"live_signals_daily_{self.provider.name}.json"

    def _load_daily_cache(self) -> None:
        try:
            doc = read_json(self._cache_path(), {})
            if doc.get("provider") != self.provider.name:
                return
            names = ("open", "high", "low", "close", "volume")
            self._daily = {s: [{"date": dt.date.fromisoformat(r[0]), **dict(zip(names, r[1:]))} for r in rows]
                           for s, rows in doc["daily"].items()}
            self._daily_key = dict(doc["keys"])
        except (ValueError, KeyError, TypeError, AttributeError):   # unreadable cache: fetch again
            self._daily, self._daily_key = {}, {}

    # ================================================================ signals and trades
    def _process(self, now: dt.datetime) -> None:
        config = load_config()
        for s in self._symbols():
            if sig := self.store.open_signal(s):
                self._follow_signal(sig, now)
            if trade := self.store.open_trade(s):
                self._follow_trade(trade, now)
            self._detect(s, now, config)
            self._announce_buy(s, now)

    def _daily_before(self, symbol: str, day: dt.date) -> list[dict] | None:
        """Completed candles before `day`, or None when the latest one is missing."""
        rows = [b for b in self._daily.get(symbol, []) if b["date"] < day]
        # >=: a special session (Muhurat, Budget Sunday) can follow the last regular trading day
        return rows if rows and rows[-1]["date"] >= previous_trading_day(day) else None

    def _detect(self, symbol: str, now: dt.datetime, config: dict) -> None:
        today = now.date()
        if not is_trading_day(today) or now.time() < MARKET_OPEN or self.store.open_signal(symbol):
            return
        daily = self._daily_before(symbol, today)
        if not daily:
            return
        s = rules.setup(daily)
        candles = [c for c in self._five.get(symbol, []) if c["t"].date() == today]
        hit = rules.find_entry(candles, s["level"], s["atr"]) if s["ok"] else None
        if not hit or hit["missed"]:
            return
        last = self.store.last_closed_signal(symbol)
        if last and last["exit_time"] >= hit["t"]:       # the level was reached while a signal was open
            return
        p = rules.levels(hit["price"], s["atr"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        if qty == 0:
            return
        until, confirmed = rules.exit_by(today)
        new = self.store.add_signal({
            "symbol": symbol, "entry_date": today, "entry_time": hit["t"], "detected_at": now,
            "level": s["level"], "atr": s["atr"], **p, "qty": qty, "exit_by": until,
            "exit_by_confirmed": int(confirmed), "ref_date": daily[-1]["date"], "ref_close": daily[-1]["close"]})
        if new:
            trade = self.store.open_trade(symbol)
            if trade and trade["signal_id"] is None and trade["buy_time"].date() == today:
                self.store.update_trade(trade["id"], signal_id=new)
            self._follow_signal(self.store.signal(new), now)

    def _rescaled(self, rec: dict) -> bool:
        """A split or bonus rewrites past prices, so saved levels no longer match the chart."""
        bar = next((b for b in self._daily.get(rec["symbol"], []) if b["date"] == rec["ref_date"]), None)
        return bool(bar) and abs(bar["close"] / rec["ref_close"] - 1) > SPLIT_TOLERANCE

    def _candles_since(self, symbol: str, since: dt.datetime, include: bool) -> list[dict]:
        """5-minute candles from `since`. Whole days older than the feed come from daily candles."""
        five = self._five.get(symbol, [])
        out = [c for c in five if c["t"] > since or (include and c["t"] == since)]
        if five and five[0]["t"].date() > since.date():
            first = five[0]["t"].date()
            old = [{**b, "t": dt.datetime.combine(b["date"], MARKET_OPEN, IST), "whole_day": True}
                   for b in self._daily.get(symbol, []) if since.date() < b["date"] < first]
            out = old + out
        return out

    def _scan(self, candles: list[dict], stop: float, target: float | None, until: dt.date,
              now: dt.datetime) -> tuple[dict | None, dt.datetime | None]:
        """(first exit or None, start of the last finished candle that was checked)."""
        checked = None
        for c in candles:
            if c["t"].date() > until:
                break
            complete = rules.is_complete(c, candles, now, self.provider.max_delay)
            hit = rules.candle_exit(c, stop, target, complete)
            if hit:
                return {**hit, "t": c["t"], "open": c["open"], "whole_day": c.get("whole_day", False)}, checked
            if complete:
                checked = c["t"]
        return None, checked

    def _follow_signal(self, sig: dict, now: dt.datetime) -> None:
        if self._rescaled(sig):
            self.store.update_signal(sig["id"], status="VOID", exit_detected=now,
                                     exit_reason="Share split or bonus: the saved levels no longer apply")
            return
        first = sig["checked_through"] is None
        candles = self._candles_since(sig["symbol"], sig["checked_through"] or sig["entry_time"], include=first)
        if first and candles and candles[0]["t"] == sig["entry_time"]:
            # That candle may have opened before the entry, so its open is not a price after the entry.
            candles = [{**candles[0], "open": max(candles[0]["open"], sig["entry"])}, *candles[1:]]
        hit, checked = self._scan(candles, sig["stop"], sig["target"], sig["exit_by"], now)
        if checked:
            self.store.update_signal(sig["id"], checked_through=checked)
        if not hit:
            hit = self._time_exit(sig, now)
        if hit:
            reason = hit["reason"] + (" (time of day not known: the app was off)" if hit.get("whole_day") else "")
            self.store.update_signal(sig["id"], status="CLOSED", exit_time=hit["t"], exit_price=hit["price"],
                                     exit_reason=reason, exit_detected=now)

    def _time_exit(self, sig: dict, now: dt.datetime) -> dict | None:
        """The official close of the 15th trading day, once it is final and both feeds cover that day."""
        if (now < dt.datetime.combine(sig["exit_by"], DAY_FINAL, IST)
                or self._daily_key.get(sig["symbol"]) != self._daily_epoch(now)):
            return None
        until, daily = sig["exit_by"], self._daily.get(sig["symbol"], [])
        five = self._five.get(sig["symbol"], [])
        end = dt.datetime.combine(until, dt.time(15, 20), IST)
        if not daily or daily[-1]["date"] < until or not five or five[-1]["t"] < end:
            return None
        bar = [b for b in daily if b["date"] <= until][-1]
        return {"t": dt.datetime.combine(bar["date"], MARKET_CLOSE, IST), "price": rules.r2(bar["close"]),
                "reason": rules.TIME}

    def _follow_trade(self, tr: dict, now: dt.datetime) -> None:
        if tr["alert_reason"] or tr["paused"]:
            return
        s = tr["symbol"]
        if self._rescaled(tr):
            note = "Share split or bonus: these levels no longer apply. Work out new ones in Groww."
            self.store.update_trade(tr["id"], paused=note)
            self.store.add_alert(self._alert_key("paused", tr), now, "CHECK", s, f"{s}: check this trade", note)
            return
        first = tr["checked_through"] is None
        candles = self._candles_since(s, tr["checked_through"] or tr["buy_time"] - rules.CANDLE, include=False)
        if first and candles and candles[0]["t"] <= tr["buy_time"]:
            # Only this candle's close is surely after the purchase.
            close = candles[0]["close"]
            candles = [{**candles[0], "open": close, "high": close, "low": close}, *candles[1:]]
        hit, checked = self._scan(candles, tr["stop"], tr["target"], tr["exit_by"], now)
        if checked:
            self.store.update_trade(tr["id"], checked_through=checked)
        note = ""
        if hit:
            before = [b["close"] for b in self._daily.get(s, []) if b["date"] < hit["t"].date()]
            if hit["reason"] == rules.STOP and before and hit["open"] < 0.8 * before[-1]:
                note = "The price fell over 20% overnight. This may be a split or bonus: check Groww first."
            elif hit["whole_day"]:
                note = "The app was off, so the time of day is not known."
        elif now >= dt.datetime.combine(tr["exit_by"], MARKET_OPEN, IST) and self._five.get(s):
            last = self._five[s][-1]
            hit = {"price": last["close"], "t": last["t"], "reason": rules.TIME}
            note = ("Sell before 15:30 today." if now.date() == tr["exit_by"] and now.time() < MARKET_CLOSE
                    else f"The exit date was {_day(tr['exit_by'])}.")
        if hit:
            self._alert_sell(tr, hit, note, now)

    @staticmethod
    def _alert_key(kind: str, tr: dict) -> str:
        """An id can be used again after a trade is removed, so the key also holds when it was recorded."""
        return f"{kind}:{tr['id']}:{tr['recorded_at'].isoformat()}"

    def _alert_sell(self, tr: dict, hit: dict, note: str, now: dt.datetime) -> None:
        self.store.update_trade(tr["id"], alert_reason=hit["reason"], alert_price=hit["price"],
                                alert_time=hit["t"], alert_detected=now, alert_note=note)
        price = "no price available" if hit["price"] is None else inr(hit["price"])
        body = f"{hit['reason']}: {price} at {_hm(hit['t'])} IST on {_day(hit['t'].date())}. {note}".strip()
        self.store.add_alert(self._alert_key("sell", tr), now, "SELL", tr["symbol"], f"{SELL}: {tr['symbol']}", body)

    def _announce_buy(self, symbol: str, now: dt.datetime) -> None:
        sig = self.store.open_signal(symbol)
        if sig and self._buy_block(sig, now) is None and not self.store.open_trade(symbol):
            self.store.add_alert(f"buy:{sig['id']}", now, "BUY", symbol, f"{BUY}: {symbol}",
                                 f"Pay at most {inr(sig['max_price'])}. Stop-loss {inr(sig['stop'])}. "
                                 "Check the live price in Groww.")

    # ================================================================ freshness
    def _latest(self, symbol: str) -> dict | None:
        return self._five[symbol][-1] if self._five.get(symbol) else None

    def _price(self, symbol: str, now: dt.datetime) -> dict | None:
        c = self._latest(symbol)
        if not c:
            return None
        age = max(now - c["t"], dt.timedelta(0))
        is_open = market_status(now)["phase"] == "open"
        stale = is_open and age > self.max_age
        if not is_open:
            label = "Market closed"
        elif stale:
            label = "Stale"
        else:
            label = "Delayed: check the price in Groww" if age > FRESH else ""
        return {"value": c["close"], "as_of": c["t"], "age_min": int(age.total_seconds() // 60),
                "stale": stale, "label": label}

    def _too_late(self, sig: dict, now: dt.datetime) -> str | None:
        return "More than 15 minutes since the app detected it" if now - sig["detected_at"] > BUY_WINDOW else None

    def _buy_block(self, sig: dict, now: dt.datetime) -> str | None:
        """Why an open signal is not a BUY SIGNAL right now; None when it is one."""
        price = self._price(sig["symbol"], now)
        if sig["skipped_at"]:
            return "You skipped this one"
        if any(t["signal_id"] == sig["id"] for t in self.store.trades()):
            return "You already traded this one"
        if late := self._too_late(sig, now):
            return late
        if market_status(now)["phase"] != "open":
            return "The market is closed"
        if not price or price["stale"]:
            return "The price is too old"
        if price["value"] <= sig["stop"]:
            return "The price is at or below the stop-loss"
        if price["value"] > sig["max_price"]:
            return f"The price is above {inr(sig['max_price'])}, the highest price to pay"
        return None

    # ================================================================ the screen
    def _view_day(self, now: dt.datetime) -> dt.date:
        """The session the levels are for: today until 15:45, then the next trading day."""
        today = now.date()
        return today if is_trading_day(today) and now.time() < DAY_DONE else next_trading_day(today)

    def _row(self, symbol: str, now: dt.datetime, config: dict) -> dict:
        price, sig, trade = self._price(symbol, now), self.store.open_signal(symbol), self.store.open_trade(symbol)
        row = {"symbol": symbol, "price": price, "level": None, "entry_time": None, "detected_at": None,
               "entry": None, "stop": None, "target": None, "exit_by": None, "exit_by_confirmed": True,
               "exit_time": None, "exit_price": None, "exit_reason": None, "qty": None, "max_loss": None,
               "card": None, "signal_id": None, "trade_id": None, "can_buy": False, "can_skip": False,
               "error": self.symbol_errors.get(symbol), "past": self._past(symbol, config)}
        if trade:
            return {**row, **self._trade_row(trade, price)}
        if sig:
            return {**row, **self._signal_row(sig, price, now, config)}
        closed = self.store.last_closed_signal(symbol)
        if closed and self._show_exit(closed, now):
            traded = any(t["signal_id"] == closed["id"] for t in self.store.trades())
            return {**row, **self._levels(closed), "action": EXIT, "signal_id": closed["id"],
                    "exit_time": closed["exit_time"], "exit_price": closed["exit_price"],
                    "exit_reason": closed["exit_reason"], "can_buy": not traded,
                    "reason": f"{closed['exit_reason']} at {inr(closed['exit_price'])}"}
        return {**row, **self._waiting_row(symbol, price, now, config)}

    def _max_loss(self, entry: float, stop: float, qty: int) -> dict:
        return rules.max_loss(entry, stop, qty, self.segment)

    def _levels(self, sig: dict) -> dict:
        return {"level": sig["level"], "entry": sig["entry"], "entry_time": sig["entry_time"],
                "detected_at": sig["detected_at"], "stop": sig["stop"], "target": sig["target"],
                "exit_by": sig["exit_by"], "exit_by_confirmed": bool(sig["exit_by_confirmed"]),
                "qty": sig["qty"], "max_loss": self._max_loss(sig["entry"], sig["stop"], sig["qty"])}

    @staticmethod
    def _show_exit(sig: dict, now: dt.datetime) -> bool:
        """An exit stays on screen until the next session opens."""
        today = now.date()
        started = is_trading_day(today) and now.time() >= MARKET_OPEN
        since = today if started else previous_trading_day(today)
        return max(sig["exit_time"], sig["exit_detected"]).date() >= since

    def _trade_row(self, tr: dict, price: dict | None) -> dict:
        out = {"level": tr["level"], "entry": tr["buy_price"], "entry_time": tr["buy_time"], "stop": tr["stop"],
               "target": tr["target"], "exit_by": tr["exit_by"], "exit_by_confirmed": bool(tr["exit_by_confirmed"]),
               "qty": tr["qty"], "max_loss": self._max_loss(tr["buy_price"], tr["stop"], tr["qty"]),
               "trade_id": tr["id"], "signal_id": tr["signal_id"]}
        if tr["alert_reason"]:
            return {**out, "action": SELL, "exit_time": tr["alert_time"], "exit_price": tr["alert_price"],
                    "exit_reason": tr["alert_reason"],
                    "reason": f"{tr['alert_reason']}. {tr['alert_note']}".strip()}
        if tr["paused"]:
            return {**out, "action": HOLD, "reason": tr["paused"]}
        reason = f"You own {tr['qty']} at {inr(tr['buy_price'])}. Keep the stop-loss at {inr(tr['stop'])} in Groww."
        if not price or price["stale"]:
            reason += " The price here is too old, so alerts can be late: check Groww."
        return {**out, "action": HOLD, "reason": reason}

    def _signal_row(self, sig: dict, price: dict | None, now: dt.datetime, config: dict) -> dict:
        out = {**self._levels(sig), "signal_id": sig["id"], "can_skip": not sig["skipped_at"]}
        traded = any(t["signal_id"] == sig["id"] for t in self.store.trades())
        out.update(can_buy=not traded, can_skip=out["can_skip"] and not traded)
        block = self._buy_block(sig, now)
        if block is None:
            card = self._card(sig, sig["qty"], out["max_loss"], config)
            return {**out, "action": BUY, "card": card, "reason": f"Pay at most {inr(sig['max_price'])}"}
        if market_status(now)["phase"] == "open" and (not price or price["stale"]):
            return {**out, "action": STALE, "reason": f"A signal is open, but {self._old_price()}"}
        return {**out, "action": HOLD, "reason": f"{self.hold_text} {block}."}

    def _old_price(self) -> str:
        return f"the price is over {int(self.max_age.total_seconds() // 60)} minutes old"

    def _card(self, p: dict, qty: int, loss: dict, config: dict) -> dict:
        used = sum(t["buy_price"] * t["qty"]
                   for store in self._stores for t in store.trades() if not t["sell_time"])
        after, capital = used + qty * p["max_price"], float(config["capital_inr"])
        return {"buy_level": p["entry"], "max_price": p["max_price"], "stop": p["stop"], "target": p["target"],
                "qty": qty, "max_loss": loss, "exit_by": p["exit_by"],
                "exit_by_confirmed": bool(p["exit_by_confirmed"]),
                "warning": (f"With your open trades this would use {inr(after, 0)}, more than your capital of "
                            f"{inr(capital, 0)}.") if after > capital else None}

    def _daily_problem(self, symbol: str, day: dt.date) -> str:
        rows, need = self._daily.get(symbol), previous_trading_day(day)
        if not rows:
            return self.symbol_errors.get(symbol) or self.error or "No daily prices yet"
        return f"The completed daily candle for {_day(need)} has not arrived (latest: {_day(rows[-1]['date'])})"

    def _waiting_row(self, symbol: str, price: dict | None, now: dt.datetime, config: dict) -> dict:
        day = self._view_day(now)
        daily = self._daily_before(symbol, day)
        if not daily:
            return {"action": STALE, "reason": self._daily_problem(symbol, day)}
        s = rules.setup(daily)
        if not s["ok"]:
            return {"action": NO_TRADE, "reason": s["reason"]}
        p = rules.plan(s["level"], s["atr"], day, config)
        if p["qty"] == 0:
            return {"action": NO_TRADE, "level": p["level"], "reason": TOO_EXPENSIVE}
        is_open = market_status(now)["phase"] == "open"
        if day == now.date():
            hit = rules.find_entry([c for c in self._five.get(symbol, []) if c["t"].date() == day],
                                   s["level"], s["atr"])
            if hit and hit["missed"]:
                return {"action": MISSED, "level": p["level"], "entry_time": hit["t"],
                        "reason": f"Missed, don't chase. It opened at {inr(hit['price'])}, too far above the buy level."}
        if is_open and (not price or price["as_of"].date() < day):
            return {"action": STALE, "level": p["level"], "reason": "No price from today yet"}
        if is_open and price["stale"]:
            return {"action": STALE, "level": p["level"], "reason": self._old_price().capitalize()}
        when = "" if day == now.date() else f" on {_day(day)}"
        return {"action": WAIT, "level": p["level"], "entry": p["entry"], "stop": p["stop"], "target": p["target"],
                "exit_by": p["exit_by"], "exit_by_confirmed": p["exit_by_confirmed"], "qty": p["qty"],
                "max_loss": p["max_loss"], "card": self._card(p, p["qty"], p["max_loss"], config),
                "can_buy": day == now.date(), "reason": f"Buy only above {inr(p['level'])}{when}"}

    def _past(self, symbol: str, config: dict) -> dict:
        """The app's own closed signals for this stock, and a replay of the rules on daily candles."""
        daily = self._daily.get(symbol)
        live = _summary([self._signal_result(s) for s in self.store.signals()
                         if s["symbol"] == symbol and s["status"] == "CLOSED"])
        if not daily or len(daily) <= rules.MIN_DAILY:
            return {"live": live, "replay": None}
        key = (symbol, daily[-1]["date"], daily[-1]["close"], config["capital_inr"],
               config["max_risk_pct_per_trade"], config["max_position_pct"])
        if key not in self._replays:
            self._replays = {k: v for k, v in self._replays.items() if k[0] != symbol}
            self._replays[key] = rules.replay(daily, config)
        return {"live": live, "replay": self._replays[key]}

    def _plan(self, now: dt.datetime, config: dict) -> dict:
        """Levels for the next session (or today's, before 15:45) from the last completed daily candle."""
        day, rows, left_out = self._view_day(now), [], []
        for s in self.watchlist():
            daily = self._daily_before(s, day)
            if not daily:
                left_out.append({"symbol": s, "reason": self._daily_problem(s, day), "problem": True})
                continue
            if self.store.open_trade(s) or self.store.open_signal(s):
                left_out.append({"symbol": s, "reason": "Already open", "problem": False})
                continue
            st = rules.setup(daily)
            p = rules.plan(st["level"], st["atr"], day, config) if st["ok"] else None
            if not p or p["qty"] == 0:
                left_out.append({"symbol": s, "reason": st["reason"] if not p else TOO_EXPENSIVE, "problem": False})
                continue
            rows.append({"symbol": s, "last_close": st["last_close"], "level": p["level"], "stop": p["stop"],
                         "target": p["target"], "max_price": p["max_price"], "qty": p["qty"],
                         "max_loss": p["max_loss"], "exit_by": p["exit_by"],
                         "exit_by_confirmed": p["exit_by_confirmed"], "skip_above": p["skip_above"],
                         "away_pct": round((p["level"] / st["last_close"] - 1) * 100, 1)})
        rows.sort(key=lambda r: r["away_pct"])
        upcoming = day > now.date()
        name = "Tomorrow's plan" if day == now.date() + dt.timedelta(days=1) else "Plan for the next trading day"
        return {"title": name if upcoming else "Today's plan", "day": day, "built_from": previous_trading_day(day),
                "settling": upcoming and previous_trading_day(day) == now.date() and now.time() < DAY_FINAL,
                "upcoming": upcoming, "rows": rows, "left_out": left_out}

    @staticmethod
    def _signal_result(s: dict) -> dict:
        return rules.result(s["entry"], s["exit_price"], s["qty"], s["stop"], s["entry_date"], s["exit_time"].date())

    @staticmethod
    def _trade_result(t: dict, price: float, when: dt.datetime) -> dict:
        return rules.result(t["buy_price"], price, t["qty"], t["stop"], t["buy_time"].date(), when.date())

    def _my_trades(self, now: dt.datetime) -> dict:
        open_, closed = [], []
        for t in self.store.trades():
            view = {k: t[k] for k in ("id", "symbol", "buy_price", "qty", "buy_time", "stop", "target", "exit_by",
                                      "sell_price", "sell_time", "alert_reason", "alert_price", "alert_time", "paused")}
            if t["sell_time"]:
                closed.append({**view, "result": self._trade_result(t, t["sell_price"], t["sell_time"])})
            else:
                price = self._price(t["symbol"], now)
                open_.append({**view, "price": price, "max_loss": self._max_loss(t["buy_price"], t["stop"], t["qty"]),
                              "if_sold_now": self._trade_result(t, price["value"], now) if price else None})
        return {"open": open_, "closed": closed, "summary": _summary([t["result"] for t in closed])}

    def _signal_record(self) -> dict:
        out = []
        for s in self.store.signals():
            out.append({**{k: s[k] for k in ("symbol", "entry_time", "detected_at", "entry", "stop", "target", "qty",
                                             "status", "exit_time", "exit_price", "exit_reason")},
                        "skipped": bool(s["skipped_at"]),
                        "result": self._signal_result(s) if s["status"] == "CLOSED" else None})
        return {"summary": _summary([s["result"] for s in out if s["result"]]), "signals": out[:100],
                "open": sum(s["status"] == "OPEN" for s in out)}

    def state(self) -> dict:
        with self._lock:
            now = self.provider.now()
            status = market_status(now)
            out = {"now": now, "provider": {"name": self.provider.name, "label": self.provider.label,
                                            "demo": self.provider.demo},
                   "intraday": self.intraday.view(now) if self.intraday else
                   {"enabled": False, "reason": self.provider.intraday_off},
                   "market": {"phase": status["phase"], "holiday": status["holiday"],
                              "calendar_known": status["calendar_known"]},
                   "error": self.error or self._setup_error,
                   "loading": self._five_at is None and not (self.error or self._setup_error),
                   "fetched_at": self._five_at, "alerts": self.store.alerts(),
                   "trades": self._my_trades(now), "record": self._signal_record(),
                   "rows": [], "plan": None, "limits": None, "watchlist": [],
                   "max_watchlist": settings.MAX_WATCHLIST}
            try:
                config = load_config()
                out["watchlist"] = self.watchlist()
                capital = float(config["capital_inr"])
                out["limits"] = {"capital": capital, "risk_pct": config["max_risk_pct_per_trade"],
                                 "position_pct": config["max_position_pct"]}
                rows = [self._row(s, now, config) for s in self._symbols()]
                out["rows"] = sorted(rows, key=lambda r: URGENCY[r["action"]])
                out["plan"] = self._plan(now, config)
                if self.intraday:
                    out["intraday"].update(self.intraday.signals_view(now, config))
            except ValueError as e:                        # config.json or watchlist.json is broken
                out["error"] = str(e)
            return out

    def chart(self, symbol: str) -> dict:
        with self._lock:
            if symbol not in self._symbols():
                raise UserError(f"{symbol} is not on the watchlist")
            five = self._five.get(symbol, [])
            daily = [{"t": b["date"], **{k: b[k] for k in ("open", "high", "low", "close")}}
                     for b in self._daily.get(symbol, [])[-90:]]
            if five and (not daily or five[-1]["t"].date() > daily[-1]["t"]):       # today, still forming
                day = [c for c in five if c["t"].date() == five[-1]["t"].date()]
                daily.append({"t": day[0]["t"].date(), "open": day[0]["open"], "high": max(c["high"] for c in day),
                              "low": min(c["low"] for c in day), "close": day[-1]["close"], "forming": True})
            days = sorted({c["t"].date() for c in five})[-2:]
            return {"symbol": symbol, "daily": daily,
                    "five_minute": [{k: c[k] for k in ("t", "open", "high", "low", "close")}
                                    for c in five if c["t"].date() in days]}

    # ================================================================ buttons
    def _planned(self, symbol: str, signal_id: int | None, day: dt.date) -> dict:
        """The signal this purchase belongs to, or the plan for a purchase before any signal."""
        sig = self.store.signal(signal_id) if signal_id else self.store.open_signal(symbol)
        if signal_id and (not sig or sig["symbol"] != symbol):
            raise UserError(f"That {symbol} signal does not exist")
        if sig:
            if any(t["signal_id"] == sig["id"] for t in self.store.trades()):
                raise UserError(f"You already recorded a trade for this {symbol} signal")
            if day < sig["entry_date"]:
                raise UserError(f"This signal began on {_day(sig['entry_date'])}; your purchase is earlier")
            return {**sig, "signal_id": sig["id"]}
        daily = self._daily_before(symbol, day)
        s = rules.setup(daily) if daily else {"ok": False}
        if not s["ok"]:
            raise UserError(f"There was no plan for {symbol} on {_day(day)}")
        p = rules.plan(s["level"], s["atr"], day, load_config())
        return {**p, "signal_id": None, "ref_date": daily[-1]["date"], "ref_close": daily[-1]["close"]}

    @staticmethod
    def _target(price: float, risk: float) -> float:
        return rules.r2(price + rules.TARGET_R * risk)

    def bought(self, symbol: str, price: float, qty: int, when: dt.datetime, signal_id: int | None = None,
               save: bool = False) -> dict:
        """Recalculate from my actual price. Nothing is stored unless `save` is true."""
        with self._lock:
            now = self.provider.now()
            if when > now + dt.timedelta(minutes=1):
                raise UserError("The purchase time is in the future")
            if self.store.open_trade(symbol):
                raise UserError(f"You already have an open {symbol} trade. Record its sale first.")
            p, config = self._planned(symbol, signal_id, when.date()), load_config()
            price = rules.r2(price)
            risk = rules.r2(price - p["stop"])
            loss, warnings = self._max_loss(price, p["stop"], qty), []
            if risk <= 0:
                warnings.append(f"Your price is at or below the stop-loss of {inr(p['stop'])}. The plan has already "
                                "failed at this price, so there is no target. Consider selling.")
            if price > p["max_price"]:
                warnings.append(f"You paid more than {inr(p['max_price'])}, the highest price in the plan. "
                                "Your risk per share is larger than planned.")
            limit = float(config["capital_inr"]) * config["max_risk_pct_per_trade"] / 100
            if risk * qty > limit:
                warnings.append(f"This trade risks {inr(risk * qty)}, above your limit of {inr(limit)}.")
            if not is_trading_day(when.date()) or not rules.in_session(when):
                warnings.append("The market was closed at that time. Check the date and time.")
            out = {"symbol": symbol, "price": price, "qty": qty, "time": when, "stop": p["stop"],
                   "target": self._target(price, risk) if risk > 0 else None,
                   "risk_per_share": max(risk, 0.0), "max_loss": loss if risk > 0 else None,
                   "exit_by": p["exit_by"], "exit_by_confirmed": bool(p["exit_by_confirmed"]),
                   "warnings": warnings, "saved": save}
            if save:
                new = self.store.add_trade({
                    "symbol": symbol, "signal_id": p["signal_id"], "level": p["level"], "planned_entry": p["entry"],
                    "max_price": p["max_price"], "buy_price": price, "qty": qty, "buy_time": when,
                    "recorded_at": now, "stop": p["stop"], "target": out["target"], "exit_by": p["exit_by"],
                    "exit_by_confirmed": int(p["exit_by_confirmed"]), "ref_date": p["ref_date"],
                    "ref_close": p["ref_close"]})
                self._follow_trade(self.store.trade(new), now)
            return out

    def skipped(self, signal_id: int) -> None:
        with self._lock:
            sig = self.store.signal(signal_id)
            if not sig:
                raise UserError("That signal does not exist")
            if any(t["signal_id"] == signal_id for t in self.store.trades()):
                raise UserError("You recorded a trade for this signal, so it was not skipped")
            self.store.update_signal(signal_id, skipped_at=self.provider.now())

    def sold(self, trade_id: int, price: float, when: dt.datetime) -> dict:
        with self._lock:
            tr = self.store.trade(trade_id)
            if not tr or tr["sell_time"]:
                raise UserError("That trade is not open")
            if when < tr["buy_time"]:
                raise UserError("The sale is earlier than the purchase")
            if when > self.provider.now() + dt.timedelta(minutes=1):
                raise UserError("The sale time is in the future")
            price = rules.r2(price)
            self.store.update_trade(trade_id, sell_price=price, sell_time=when)
            return {"symbol": tr["symbol"], "same_day": when.date() == tr["buy_time"].date(),
                    **self._trade_result(tr, price, when)}

    def stop_placed(self, trade_id: int) -> None:
        raise UserError("Only intraday trades ask for this")

    def check(self, text: str) -> dict:
        raise UserError("Only the Intraday tab checks a stock by name")

    def uncheck(self, symbol: str) -> None:
        raise UserError("Only the Intraday tab checks a stock by name")

    def remove_trade(self, trade_id: int) -> None:
        with self._lock:
            if not self.store.trade(trade_id):
                raise UserError("That trade does not exist")
            self.store.delete_trade(trade_id)

    def set_watchlist(self, items) -> list[str]:
        if self.provider.demo:
            raise UserError("The demo uses its own invented stocks")
        try:
            out = settings.save_watchlist(items)
        except ValueError as e:
            raise UserError(str(e)) from e
        with self._lock:
            self._daily_errors, self._five_errors = {}, {}
        return out

    def demo_step(self, step: str) -> None:
        if not self.provider.demo:
            raise UserError("Only the demo has a clock you can move")
        with self._fetching, self._lock:
            if step == "restart":
                self.store.clear()
                self.provider.restart()
                self._daily, self._daily_key, self._five, self._five_at = {}, {}, {}, None
            else:
                try:
                    self.provider.jump(step)
                except ValueError as e:
                    raise UserError(str(e)) from e
            self.store.set_meta("demo_clock", self.provider.save())
            self._daily_tried, self._next_try = {}, float("-inf")
        self.refresh()


def _summary(results: list[dict]) -> dict:
    rs = [r["r"] for r in results if r["r"] is not None]
    wins = sum(r["net"] > 0 for r in results)
    return {"count": len(results), "wins": wins,
            "win_rate": round(100 * wins / len(results)) if results else None,
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "net": rules.r2(sum(r["net"] for r in results)), "charges": rules.r2(sum(r["charges"] for r in results))}
