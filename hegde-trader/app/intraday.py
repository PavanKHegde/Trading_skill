"""The Intraday screen: its own rules, signals, trades and record, on the swing engine's prices.

It never fetches. The swing engine asks for one batch a minute and calls `_process` here afterwards.
"""
from __future__ import annotations

import datetime as dt

from shared.charges_calc import inr
from shared.india_constants import IST, MARKET_CLOSE
from shared.market_calendar import is_trading_day, next_trading_day
from shared.workspace import home, load_config, read_json, write_json

from . import intraday_checks as checks
from . import intraday_rules as ir
from . import rules
from .engine import FRESH, HOLD, NO_TRADE, STALE, TOO_EXPENSIVE, URGENCY, WAIT, Engine, UserError, _day, _summary
from .providers import ProviderError
from .store import Store

BUY_WITHIN = dt.timedelta(minutes=5)         # after the breakout candle closed; later entries are chasing
SELL_FROM = dt.time(15, 0)                   # my own trades: ask a little before 15:05, selling takes time
RESULTS_RETRY = 1800                         # seconds
RESULTS_KEPT = 7                             # days a results date is trusted when Yahoo cannot be asked
REMIND_STOP = dt.timedelta(minutes=2)
NO_BREAKOUT = "The first 15 minutes moved too little: charges would eat the profit"
SPLIT = "Share split or bonus: the saved levels no longer apply"


def _feed(name: str) -> property:
    return property(lambda self: getattr(self.feed, name))


class IntradayEngine(Engine):
    segment = "intraday"
    max_age = FRESH
    hold_text = "Signal open, but don't buy."

    _five, _minute, _daily, _five_at = _feed("_five"), _feed("_minute"), _feed("_daily"), _feed("_five_at")
    _daily_errors, _five_errors, error = _feed("_daily_errors"), _feed("_five_errors"), _feed("error")

    def __init__(self, feed: Engine, store: Store):
        self.feed, self.store = feed, store
        self.provider, self._lock = feed.provider, feed._lock
        self._replays: dict[tuple, dict] = {}
        self._stores = feed._stores = [feed.store, store]      # both screens spend the same capital
        self._spreads: dict[int, dict] = {}                    # signal id: the latest buy-sell gap check
        self._results_tried: tuple = (None, 0.0)               # (day, clock) of the last request
        self._results: dict[str, dict] = self._load_results()  # {symbol: {"checked": date, "dates": [date]}}
        feed.intraday = self

    def refresh(self) -> bool:
        return self.feed.refresh()

    def set_watchlist(self, items) -> list[str]:
        return self.feed.set_watchlist(items)

    # ================================================================ candles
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
        today = now.date()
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
        return checks.for_day(day, self._daily_before(symbol, day), first and first["open"],
                              self._dates(symbol, day), config)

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
        found = ir.scan(self._completed(symbol, today), config)
        if not found["entry"] or checks.failed(self._checks(symbol, today, config)):
            return
        box, hit = found["range"], found["entry"]
        p = ir.levels(hit["price"], box["middle"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        if qty == 0:
            return
        daily = self._daily_before(symbol, today)
        ref = daily[-1] if daily else {"date": today, "close": p["entry"]}
        new = self.store.add_signal({           # ignored when this stock already had its signal today
            "symbol": symbol, "entry_date": today, "entry_time": hit["t"], "detected_at": now,
            "level": found["level"], "atr": rules.r2(box["high"] - box["low"]), **p, "qty": qty, "exit_by": today,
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
        return "More than 5 minutes since the breakout" if now - sig["entry_time"] > BUY_WITHIN else None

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
        today, clock = now.date(), now.time()
        day = self._session(now)
        if day != today:
            bad = checks.failed([checks.event_day(day), checks.results_day(self._dates(symbol, day), day)])
            if bad:
                why = f"{bad['name']}: {bad['text']}. No intraday trade in it on {_day(day)}"
                return {"action": NO_TRADE, "reason": why}
            return {"action": WAIT, "reason": f"Market closed. The next buy level is set at 09:30 on {_day(day)}"}
        if bad := checks.failed(self._checks(symbol, day, config)):
            return {"action": NO_TRADE, "reason": f"{bad['name']}: {bad['text']}. No intraday trade in it today"}
        if clock < ir.RANGE_END:
            return {"action": WAIT, "reason": "The buy level is set at 09:30, from the first 15 minutes"}
        done = self._completed(symbol, today)
        found = ir.scan(done, config)
        box = found["range"]
        out = {"level": found["level"]}
        if not price or price["as_of"].date() < today:
            return {**out, "action": STALE, "reason": "No price from today yet"}
        if price["stale"]:
            return {**out, "action": STALE, "reason": self._old_price().capitalize()}
        if not box:
            return {**out, "action": STALE, "reason": "Prices for 09:15 to 09:30 are missing, so there is no buy level"}
        if found["level"] is None:
            return {**out, "action": NO_TRADE, "reason": NO_BREAKOUT}
        p = ir.levels(found["entry"]["price"] if found["entry"] else found["level"], box["middle"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        if qty == 0:
            return {**out, "action": NO_TRADE, "reason": TOO_EXPENSIVE}
        if clock >= ir.ENTRY_END:
            return {**out, "action": NO_TRADE, "reason": "No valid breakout by 14:30, so no intraday trade today"}
        level = inr(found["level"])
        tried = f" The last try did not count: {found['problem']}." if found["problem"] else ""
        if done[-1]["close"] > found["level"]:
            reason = f"Above {level} without a valid breakout.{tried} It must close back below, then above again"
        else:
            reason = f"Buy only after a 5-minute candle closes above {level}.{tried}"
        return {**out, "action": WAIT, "stop": p["stop"], "target": p["target"], "qty": qty, "exit_by": today,
                "max_loss": self._max_loss(p["entry"], p["stop"], qty), "estimate": True, "reason": reason}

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
        return {"enabled": True, "reason": None, "rows": [], "replay": None, "today": None, "event": None,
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
