"""The Intraday screen: its own rules, signals, trades and record, on the swing engine's prices.

It never fetches. The swing engine asks for one batch a minute and calls `_process` here afterwards.
"""
from __future__ import annotations

import datetime as dt

from shared.charges_calc import inr
from shared.india_constants import IST, MARKET_CLOSE
from shared.market_calendar import is_trading_day, next_trading_day

from . import intraday_rules as ir
from . import rules
from .engine import FRESH, NO_TRADE, STALE, TOO_EXPENSIVE, URGENCY, WAIT, Engine, UserError, _day, _summary
from .store import Store

BUY_WITHIN = dt.timedelta(minutes=5)         # after the breakout candle closed; later entries are chasing
SELL_FROM = dt.time(15, 0)                   # my own trades: ask a little before 15:05, selling takes time
SPLIT = "Share split or bonus: the saved levels no longer apply"


def _feed(name: str) -> property:
    return property(lambda self: getattr(self.feed, name))


class IntradayEngine(Engine):
    segment = "intraday"
    max_age = FRESH

    _five, _minute, _daily, _five_at = _feed("_five"), _feed("_minute"), _feed("_daily"), _feed("_five_at")
    _daily_errors, _five_errors, error = _feed("_daily_errors"), _feed("_five_errors"), _feed("error")

    def __init__(self, feed: Engine, store: Store):
        self.feed, self.store = feed, store
        self.provider, self._lock = feed.provider, feed._lock
        self._replays: dict[tuple, dict] = {}
        self._stores = feed._stores = [feed.store, store]      # both screens spend the same capital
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

    # ================================================================ signals and trades
    def _detect(self, symbol: str, now: dt.datetime, config: dict) -> None:
        today = now.date()
        if not is_trading_day(today) or self.store.open_signal(symbol):
            return
        found = ir.scan(self._completed(symbol, today))
        if not found["entry"]:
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
            "level": box["high"], "atr": rules.r2(box["high"] - box["low"]), **p, "qty": qty, "exit_by": today,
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

    # ================================================================ the screen
    def _row(self, symbol: str, now: dt.datetime, config: dict) -> dict:
        row = {"estimate": False, **super()._row(symbol, now, config)}
        paid, profit = row["entry"] or row["level"], None
        if paid and row["target"] and row["qty"]:
            r = rules.result(paid, row["target"], row["qty"], row["stop"], now.date(), now.date())
            profit = {"total": r["net"], "charges": r["charges"]}
        return {**row, "target_profit": profit}

    def _waiting_row(self, symbol: str, price: dict | None, now: dt.datetime, config: dict) -> dict:
        today, clock = now.date(), now.time()
        if not is_trading_day(today) or clock >= MARKET_CLOSE:
            return {"action": WAIT, "reason": f"Market closed. The next buy level is set at 09:30 on "
                                              f"{_day(next_trading_day(today))}"}
        if clock < ir.RANGE_END:
            return {"action": WAIT, "reason": "The buy level is set at 09:30, from the first 15 minutes"}
        done = self._completed(symbol, today)
        found = ir.scan(done)
        box = found["range"]
        out = {"level": box["high"] if box else None}
        if not price or price["as_of"].date() < today:
            return {**out, "action": STALE, "reason": "No price from today yet"}
        if price["stale"]:
            return {**out, "action": STALE, "reason": self._old_price().capitalize()}
        if not box:
            return {**out, "action": STALE, "reason": "Prices for 09:15 to 09:30 are missing, so there is no buy level"}
        p = ir.levels(found["entry"]["price"] if found["entry"] else box["high"], box["middle"])
        qty = rules.quantity(p["entry"], p["stop"], config)
        if qty == 0:
            return {**out, "action": NO_TRADE, "reason": TOO_EXPENSIVE}
        if clock >= ir.ENTRY_END:
            return {**out, "action": NO_TRADE, "reason": "No valid breakout by 14:30, so no intraday trade today"}
        level = inr(box["high"])
        tried = f" The last try did not count: {found['problem']}." if found["problem"] else ""
        if done[-1]["close"] > box["high"]:
            reason = f"Above {level} without a valid breakout.{tried} It must close back below, then above again"
        else:
            reason = f"Buy only after a 5-minute candle closes above {level}.{tried}"
        return {**out, "action": WAIT, "stop": p["stop"], "target": p["target"], "qty": qty, "exit_by": today,
                "max_loss": self._max_loss(p["entry"], p["stop"], qty), "estimate": True, "reason": reason}

    def _past(self, symbol: str, config: dict) -> dict:
        """The app's own closed intraday signals, and a replay of the rules on about 55 days of candles."""
        live = _summary([self._signal_result(s) for s in self.store.signals()
                         if s["symbol"] == symbol and s["status"] == "CLOSED"])
        five = self._five.get(symbol)
        if not five or symbol not in self.feed._covered:
            return {"live": live, "replay": None}
        last = five[-1]["t"]
        key = (symbol, five[0]["t"], last.date(), last.time() >= ir.EXIT_AT, config["capital_inr"],
               config["max_risk_pct_per_trade"], config["max_position_pct"])
        if key not in self._replays:
            self._replays = {k: v for k, v in self._replays.items() if k[0] != symbol}
            self._replays[key] = ir.replay(five, config)
        return {"live": live, "replay": self._replays[key]}

    def view(self, now: dt.datetime) -> dict:
        return {"enabled": True, "reason": None, "rows": [], "replay": None, "alerts": self.store.alerts(),
                "trades": self._my_trades(now), "record": self._signal_record()}

    def signals_view(self, now: dt.datetime, config: dict) -> dict:
        rows = [self._row(s, now, config) for s in self._symbols()]
        past = [r["past"]["replay"] for r in rows if r["past"]["replay"]]
        total = {k: rules.r2(sum(p[k] for p in past)) for k in ("trades", "wins", "net")}
        total.update(stocks=len(past), sessions=max((p["sessions"] for p in past), default=0))
        return {"rows": sorted(rows, key=lambda r: URGENCY[r["action"]]), "replay": total if past else None}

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
