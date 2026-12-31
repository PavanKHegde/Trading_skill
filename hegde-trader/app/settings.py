"""Settings from .env, trader/config.json and trader/watchlist.json."""
from __future__ import annotations

import os
from pathlib import Path

from shared import symbols as sym
from shared.workspace import REPO_ROOT, home, read_json, write_json

DEFAULT_WATCHLIST = ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "ITC", "SBIN", "LT",
                     "BHARTIARTL", "AXISBANK"]
MAX_WATCHLIST = 25
DEFAULT_PORT = 8750


def env(path: Path | None = None) -> dict:
    """KEY=value lines from .env; real environment variables win."""
    p, out = path or REPO_ROOT / ".env", {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            key, eq, value = line.partition("=")
            if eq and not key.strip().startswith("#"):
                out[key.strip()] = value.strip().strip("'\"")
    return {**out, **os.environ}


def clean_watchlist(items) -> list[str]:
    """Upper-case NSE symbols, no repeats, at most MAX_WATCHLIST. Raises ValueError with a plain reason."""
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise ValueError("The watchlist must be a list of NSE symbols")
    out = []
    for item in items:
        s, exchange = sym.parse(item)
        if exchange != "NSE":
            raise ValueError(f"{item}: only NSE stocks are supported")
        if s not in out:
            out.append(s)
    if not out:
        raise ValueError("The watchlist needs at least one stock")
    if len(out) > MAX_WATCHLIST:
        raise ValueError(f"The watchlist can hold {MAX_WATCHLIST} stocks; this one has {len(out)}")
    return out


def _path() -> Path:
    return home() / "watchlist.json"


def load_watchlist() -> list[str]:
    data = read_json(_path())
    if data is None:
        return save_watchlist(DEFAULT_WATCHLIST)
    return clean_watchlist(data.get("symbols") if isinstance(data, dict) else data)


def save_watchlist(items: list[str]) -> list[str]:
    """Other keys in the file belong to the agent skills and are kept."""
    symbols = clean_watchlist(items)
    data = read_json(_path(), {})
    write_json(_path(), {**(data if isinstance(data, dict) else {}), "symbols": symbols})
    return symbols
