"""python -m app"""
from __future__ import annotations

import sys

from shared.workspace import home

from . import settings
from .engine import Engine
from .intraday import IntradayEngine
from .providers import ProviderError, get_provider
from .server import HOST, serve
from .shortterm import ShortTermEngine
from .store import Store


def main() -> int:
    env = settings.env()
    try:
        provider = get_provider(env.get("DATA_PROVIDER", "yahoo"))
        port = int(env.get("PORT") or settings.DEFAULT_PORT)
    except (ProviderError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    engine = Engine(provider, Store(home() / f"live_signals_{provider.name}.db", provider.name))
    if provider.intraday_off is None:
        IntradayEngine(engine, Store(home() / f"live_signals_{provider.name}_intraday.db", provider.name))
    if not provider.demo:
        ShortTermEngine(engine, Store(home() / f"live_signals_{provider.name}_short.db", provider.name))
    try:
        serve(engine, port)
    except OSError as e:
        print(f"error: cannot use {HOST}:{port} ({e.strerror}). Is the app already running? "
              "Set PORT in .env to use another port.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
