"""Price providers behind one interface. A provider only reads prices.

Exactly one is chosen at start-up by DATA_PROVIDER. Nothing here falls back to another one.
"""
from __future__ import annotations

import abc
import datetime as dt

NAMES = ("yahoo", "demo")


class ProviderError(RuntimeError):
    """Prices could not be read. Shown on screen as it is."""


class RateLimited(ProviderError):
    """The provider asked us to slow down (HTTP 429)."""


class Provider(abc.ABC):
    name = "base"
    label = "Base"
    max_delay = dt.timedelta(minutes=20)     # how late a candle can arrive
    intraday_off: str | None = "Intraday is not available with these prices."     # None: intraday works
    demo = False

    @abc.abstractmethod
    def now(self) -> dt.datetime:
        """Current time in IST. Only the demo provider has a clock of its own."""

    @abc.abstractmethod
    def daily(self, symbols: list[str], years: int = 2) -> tuple[dict[str, list[dict]], dict[str, str]]:
        """({symbol: daily candles, oldest first}, {symbol: error}) as one batch."""

    @abc.abstractmethod
    def five_minute(self, symbols: list[str], days: int = 5) -> tuple[dict[str, list[dict]], dict[str, str]]:
        """({symbol: 5-minute candles, oldest first}, {symbol: error}) as one batch."""

    def one_minute(self, symbols: list[str]) -> tuple[dict[str, list[dict]], dict[str, str]]:
        """The latest session's 1-minute candles in the same form. Needed only when intraday works."""
        raise ProviderError(f"{self.label} has no 1-minute prices")

    def results_dates(self, symbols: list[str]) -> tuple[dict[str, list[dt.date]], dict[str, str]]:
        """({symbol: recent and coming results dates in India}, {symbol: error}). Only for intraday."""
        raise ProviderError(f"{self.label} has no results dates")

    def earnings(self, symbols: list[str]) -> tuple[dict[str, list[dict]], dict[str, str]]:
        """({symbol: [{"date", "estimate", "reported"}] of profit per share, oldest first}, {symbol: error}).
        Only for short term. A report that is not out yet has "reported": None."""
        raise ProviderError(f"{self.label} has no company results")

    def company(self, symbol: str, name: str) -> dict:
        """Growth, debt, forecasts and results-call summaries of one company; None for what is not known."""
        raise ProviderError(f"{self.label} has no company figures")

    def find(self, text: str) -> dict[str, str]:
        """{NSE symbol: company name} for a name as people type it, best match first. Only for intraday."""
        raise ProviderError(f"{self.label} cannot look up a company name")

    def quote(self, symbol: str) -> dict | None:
        """{"bid", "ask"} now, or None when either is missing. Only for intraday."""
        raise ProviderError(f"{self.label} has no buy and sell prices")


def get_provider(name: str, **kw) -> Provider:
    key = (name or "yahoo").strip().lower()
    if key == "yahoo":
        from .yahoo import YahooProvider
        return YahooProvider(**kw)
    if key == "demo":
        from .demo import DemoProvider
        return DemoProvider(**kw)
    if key == "angelone":
        raise ProviderError("DATA_PROVIDER=angelone is not built yet. Use yahoo or demo.")
    raise ProviderError(f"Unknown DATA_PROVIDER {name!r}. Use one of: {', '.join(NAMES)}.")
