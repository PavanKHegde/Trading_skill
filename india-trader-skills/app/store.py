"""SQLite storage for signals, my trades and alerts. One file per price provider, so never mixed."""
from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, entry_date TEXT NOT NULL,
  entry_time TEXT NOT NULL, detected_at TEXT NOT NULL,
  level REAL NOT NULL, atr REAL NOT NULL, entry REAL NOT NULL, stop REAL NOT NULL, risk REAL NOT NULL,
  target REAL NOT NULL, max_price REAL NOT NULL, qty INTEGER NOT NULL,
  exit_by TEXT NOT NULL, exit_by_confirmed INTEGER NOT NULL,
  ref_date TEXT NOT NULL, ref_close REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED', 'VOID')),
  skipped_at TEXT, checked_through TEXT,
  exit_time TEXT, exit_price REAL, exit_reason TEXT, exit_detected TEXT,
  UNIQUE (symbol, entry_date));
CREATE UNIQUE INDEX IF NOT EXISTS one_open_signal ON signals (symbol) WHERE status = 'OPEN';
CREATE TRIGGER IF NOT EXISTS levels_never_change BEFORE UPDATE OF symbol, entry_date, entry_time, level,
  entry, stop, target ON signals BEGIN SELECT RAISE(ABORT, 'saved signal levels never change'); END;
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, signal_id INTEGER REFERENCES signals (id),
  level REAL NOT NULL, planned_entry REAL NOT NULL, max_price REAL NOT NULL,
  buy_price REAL NOT NULL, qty INTEGER NOT NULL, buy_time TEXT NOT NULL, recorded_at TEXT NOT NULL,
  stop REAL NOT NULL, target REAL, exit_by TEXT NOT NULL, exit_by_confirmed INTEGER NOT NULL,
  ref_date TEXT NOT NULL, ref_close REAL NOT NULL,
  checked_through TEXT, paused TEXT,
  alert_reason TEXT, alert_price REAL, alert_time TEXT, alert_detected TEXT, alert_note TEXT,
  sell_price REAL, sell_time TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_trade ON trades (symbol) WHERE sell_time IS NULL;
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, created TEXT NOT NULL,
  kind TEXT NOT NULL, symbol TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL);
"""

_TIMES = {"entry_time", "detected_at", "skipped_at", "checked_through", "exit_time", "exit_detected",
          "buy_time", "recorded_at", "alert_time", "alert_detected", "sell_time", "created"}
_DATES = {"entry_date", "exit_by", "ref_date"}


def _load(row: sqlite3.Row) -> dict:
    out = dict(row)
    for k, v in out.items():
        if v is not None and k in _TIMES:
            out[k] = dt.datetime.fromisoformat(v)
        elif v is not None and k in _DATES:
            out[k] = dt.date.fromisoformat(v)
    return out


def _dump(v):
    return v.isoformat() if isinstance(v, (dt.datetime, dt.date)) else v


class Store:
    def __init__(self, path: Path | str, provider: str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        owner = self.meta("provider")
        if owner is None:
            self.set_meta("provider", provider)
        elif owner != provider:
            raise ValueError(f"{path} holds {owner} signals; it cannot be used with {provider}")

    def _all(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            return [_load(r) for r in self._db.execute(sql, args).fetchall()]

    def _one(self, sql: str, args=()) -> dict | None:
        rows = self._all(sql, args)
        return rows[0] if rows else None

    def _insert(self, table: str, row: dict, ignore: bool = False) -> int | None:
        cols = ", ".join(row)
        sql = f"INSERT {'OR IGNORE ' if ignore else ''}INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))})"
        with self._lock:
            cur = self._db.execute(sql, [_dump(v) for v in row.values()])
            return cur.lastrowid if cur.rowcount else None

    def _update(self, table: str, row_id: int, changes: dict) -> None:
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self._lock:
            self._db.execute(f"UPDATE {table} SET {sets} WHERE id = ?", [*map(_dump, changes.values()), row_id])

    # ---------------------------------------------------------------- meta
    def meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # ---------------------------------------------------------------- signals
    def add_signal(self, row: dict) -> int | None:
        """None when this stock already has a signal for that day, or one still open."""
        return self._insert("signals", row, ignore=True)

    def update_signal(self, signal_id: int, **changes) -> None:
        self._update("signals", signal_id, changes)

    def signal(self, signal_id: int) -> dict | None:
        return self._one("SELECT * FROM signals WHERE id = ?", (signal_id,))

    def open_signal(self, symbol: str) -> dict | None:
        return self._one("SELECT * FROM signals WHERE symbol = ? AND status = 'OPEN'", (symbol,))

    def last_closed_signal(self, symbol: str) -> dict | None:
        return self._one("SELECT * FROM signals WHERE symbol = ? AND status = 'CLOSED' "
                         "ORDER BY exit_time DESC LIMIT 1", (symbol,))

    def signals(self) -> list[dict]:
        return self._all("SELECT * FROM signals ORDER BY entry_time DESC, id DESC")

    # ---------------------------------------------------------------- my trades
    def add_trade(self, row: dict) -> int:
        return self._insert("trades", row)

    def update_trade(self, trade_id: int, **changes) -> None:
        self._update("trades", trade_id, changes)

    def delete_trade(self, trade_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM trades WHERE id = ?", (trade_id,))

    def trade(self, trade_id: int) -> dict | None:
        return self._one("SELECT * FROM trades WHERE id = ?", (trade_id,))

    def open_trade(self, symbol: str) -> dict | None:
        return self._one("SELECT * FROM trades WHERE symbol = ? AND sell_time IS NULL", (symbol,))

    def trades(self) -> list[dict]:
        return self._all("SELECT * FROM trades ORDER BY buy_time DESC, id DESC")

    def tracked_symbols(self) -> list[str]:
        """Stocks that must be followed even after they leave the watchlist."""
        with self._lock:
            rows = self._db.execute("SELECT symbol FROM signals WHERE status = 'OPEN' UNION "
                                    "SELECT symbol FROM trades WHERE sell_time IS NULL").fetchall()
        return [r["symbol"] for r in rows]

    # ---------------------------------------------------------------- alerts
    def add_alert(self, key: str, created: dt.datetime, kind: str, symbol: str, title: str, body: str) -> None:
        self._insert("alerts", {"key": key, "created": created, "kind": kind, "symbol": symbol,
                                "title": title, "body": body}, ignore=True)

    def alerts(self, limit: int = 30) -> list[dict]:
        return self._all("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,))

    def clear(self) -> None:
        """Demo only: start again from nothing."""
        with self._lock:
            for table in ("alerts", "trades", "signals"):
                self._db.execute(f"DELETE FROM {table}")
