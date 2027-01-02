"""Local web server for the Live Signals screen. Listens on 127.0.0.1 only."""
from __future__ import annotations

import datetime as dt
import json
import math
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from shared import symbols as sym
from shared.india_constants import IST

from .engine import Engine, UserError

HOST = "127.0.0.1"
STATIC = Path(__file__).parent / "static"
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; " \
      "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
MAX_BODY = 20_000
SHORT_OFF = {"enabled": False, "reason": "Short term works with real prices only. Start the app with DATA_PROVIDER=yahoo."}


def _json(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def _number(body: dict, key: str, what: str) -> float:
    try:
        v = float(body.get(key))
    except (TypeError, ValueError):
        raise UserError(f"Enter the {what} as a number") from None
    if not math.isfinite(v) or v <= 0:
        raise UserError(f"The {what} must be more than zero")
    return v


def _whole(body: dict, key: str, what: str) -> int:
    v = _number(body, key, what)
    if v != int(v):
        raise UserError(f"The {what} must be a whole number")
    return int(v)


def _time(body: dict) -> dt.datetime:
    """A wall-clock time typed on the page; always India time."""
    try:
        t = dt.datetime.fromisoformat(str(body.get("time")))
    except ValueError:
        raise UserError("Enter the date and time") from None
    return t.replace(tzinfo=IST) if t.tzinfo is None else t.astimezone(IST)


def _symbol(body: dict) -> str:
    try:
        return sym.parse(body.get("symbol"))[0]
    except sym.SymbolError as e:
        raise UserError(str(e)) from None


def _bought(engine: Engine, body: dict):
    signal_id = body.get("signal_id")
    return engine.bought(_symbol(body), _number(body, "price", "price"), _whole(body, "qty", "quantity"),
                         _time(body), _whole(body, "signal_id", "signal") if signal_id is not None else None,
                         save=body.get("save") is True)


def _book(engine: Engine, mode) -> Engine:
    """Swing, intraday and short term have the same buttons but separate signals and trades."""
    if mode in (None, "", "swing"):
        return engine
    if mode == "intraday" and engine.intraday:
        return engine.intraday
    if mode == "short" and engine.short:
        return engine.short
    raise UserError(f"{'Short term' if mode == 'short' else 'Intraday'} is off")


ACTIONS = {
    "/api/bought": _bought,
    "/api/skipped": lambda e, b: e.skipped(_whole(b, "signal_id", "signal")),
    "/api/sold": lambda e, b: e.sold(_whole(b, "trade_id", "trade"), _number(b, "price", "price"), _time(b)),
    "/api/remove-trade": lambda e, b: e.remove_trade(_whole(b, "trade_id", "trade")),
    "/api/stop-placed": lambda e, b: e.stop_placed(_whole(b, "trade_id", "trade")),
    "/api/check": lambda e, b: e.check(b.get("name")),
    "/api/uncheck": lambda e, b: e.uncheck(_symbol(b)),
    "/api/watchlist": lambda e, b: e.set_watchlist(b.get("symbols")),
    "/api/demo": lambda e, b: e.demo_step(str(b.get("step"))),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "LiveSignals"
    sys_version = ""
    engine: Engine

    def log_message(self, *args):          # keep the terminal quiet
        pass

    def _send(self, code: int, body: bytes, kind: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _reply(self, code: int, data) -> None:
        self._send(code, json.dumps(data, default=_json, ensure_ascii=False).encode(), "application/json")

    def _local(self) -> bool:
        """Refuse other host names and other sites, so no web page can reach this server through the browser."""
        port = self.server.server_address[1]
        hosts = {f"{HOST}:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin in {f"http://{h}" for h in hosts})

    def _guard(self, work) -> None:
        if not self._local():
            return self._reply(403, {"error": "This page only works on 127.0.0.1"})
        try:
            work()
        except UserError as e:
            self._reply(400, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001 - keep serving; the details go to the terminal
            traceback.print_exc()
            self._reply(500, {"error": "Something went wrong in the app. Details are in the terminal."})

    def do_GET(self):
        self._guard(self._get)

    def do_POST(self):
        self._guard(self._post)

    def _get(self) -> None:
        url = urlsplit(self.path)
        if url.path in FILES:
            name, kind = FILES[url.path]
            return self._send(200, (STATIC / name).read_bytes(), kind)
        if url.path == "/api/state":
            short = self.engine.short
            return self._reply(200, {**self.engine.state(), "short": short.view() if short else SHORT_OFF})
        if url.path == "/api/company":
            return self._reply(200, _book(self.engine, "short").company(parse_qs(url.query).get("symbol", [""])[0]))
        if url.path == "/api/analysis":
            symbol = parse_qs(url.query).get("symbol", [""])[0]
            return self._reply(200, _book(self.engine, "intraday").analysis(symbol))
        if url.path == "/api/chart":
            return self._reply(200, self._chart(parse_qs(url.query)))
        self._reply(404, {"error": "Not found"})

    def _chart(self, query: dict) -> dict:
        return _book(self.engine, query.get("mode", [""])[0]).chart(query.get("symbol", [""])[0])

    def _post(self) -> None:
        action = ACTIONS.get(self.path)
        size = self.headers.get("Content-Length", "")
        if not action:
            return self._reply(404, {"error": "Not found"})
        if "application/json" not in self.headers.get("Content-Type", "") or not size.isdigit() \
                or int(size) > MAX_BODY:
            return self._reply(400, {"error": "Bad request"})
        try:
            body = json.loads(self.rfile.read(int(size)))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self._reply(400, {"error": "Bad request"})
        self._reply(200, {"ok": True, "result": action(_book(self.engine, body.get("mode")), body)})


def poll(engine: Engine, stop: threading.Event) -> None:
    """The engine paces itself; this only gives it regular chances to run."""
    while not stop.is_set():
        try:
            engine.refresh()
        except Exception as e:  # noqa: BLE001 - one bad cycle must not end price updates
            traceback.print_exc()
            engine.error = f"Update failed: {type(e).__name__}. Details are in the terminal."
        stop.wait(2)


def make_server(engine: Engine, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"engine": engine})
    server = ThreadingHTTPServer((HOST, port), handler)
    server.daemon_threads = True
    return server


def serve(engine: Engine, port: int) -> None:
    server, stop = make_server(engine, port), threading.Event()
    for each in filter(None, (engine, engine.short)):        # side by side, so neither waits for the other
        threading.Thread(target=poll, args=(each, stop), daemon=True).start()
    print(f"Live Signals: http://{HOST}:{server.server_address[1]}  (prices: {engine.provider.label})")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
