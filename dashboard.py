#!/usr/bin/env python3
"""Read-only browser dashboard for the polybtc paper bot.

  python dashboard.py
  python dashboard.py --port 8766
  python dashboard.py --host 127.0.0.1

Serves logs next to this file and the page in static/. It does not read the
environment file, does not import the trading loop, and does not send orders.
Ctrl+C stops the dashboard only. pnl_chart.py is a separate program.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import dashboard_data
from dashboard_data import Query, Store

ROOT = Path(__file__).resolve().parent
STATIC_ROOT = ROOT / "static"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766
log = logging.getLogger("dashboard")

_CLIENT_DISCONNECT = (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)

_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def host_is_local(host: str) -> bool:
    """True for loopback names. 0.0.0.0 and other interfaces are not local."""
    text = (host or "").strip().lower().strip("[]")
    if text in {"localhost", "::1"}:
        return True
    return text.startswith("127.")


def bind_warning(host: str) -> str | None:
    if host_is_local(host):
        return None
    return (
        f"WARNING: binding to {host}, which is not a localhost address. "
        "The dashboard is read-only and does not place orders, but it will expose logs on that interface."
    )


def _one(params: dict, name: str, default: str = "") -> str:
    values = params.get(name)
    if not values:
        return default
    return values[0]


def _integer(text: str, default: int, name: str) -> int:
    if text == "":
        return default
    try:
        return int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def query_from_path(path: str) -> Query:
    params = urllib.parse.parse_qs(urllib.parse.urlparse(path).query, keep_blank_values=False)
    official = _one(params, "official", "1")
    return Query(
        preset=_one(params, "preset", "today") or "today",
        start=_one(params, "start") or None,
        end=_one(params, "end") or None,
        group=_one(params, "group", "day") or "day",
        q=_one(params, "q"),
        sort=_one(params, "sort", "settle_et") or "settle_et",
        direction=_one(params, "dir", "desc") or "desc",
        page=_integer(_one(params, "page", ""), 1, "page"),
        page_size=_integer(_one(params, "page_size", ""), 50, "page_size"),
        side=_one(params, "side"),
        result=_one(params, "result"),
        official_only=official != "0",
        mode=_one(params, "mode"),
    )


def static_file(url_path: str, root: Path = STATIC_ROOT) -> Path | None:
    """A file under static/, or None. Rejects paths that leave that directory."""
    if not url_path.startswith("/static/"):
        return None
    rel = url_path[len("/static/"):]
    if not rel or rel.endswith("/"):
        return None
    parts = rel.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    candidate = (root / Path(*parts)).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    if candidate.is_file():
        return candidate
    return None


def serve(store: Store, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, static_root: Path = STATIC_ROOT):
    """Threading HTTP server. PNG-style refreshes can abort a write; that is not a failure."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            try:
                self._dispatch()
            except _CLIENT_DISCONNECT as exc:
                self._client_left(exc)
            except ValueError as exc:
                self._json(400, {"ok": False, "error": str(exc), "orders": "not sent"})
            except Exception:
                log.exception("dashboard request failed")
                self._json(500, {"ok": False, "error": "request failed", "orders": "not sent"})

        def _dispatch(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._file(static_root / "index.html")
                return
            if path.startswith("/static/"):
                target = static_file(path, static_root)
                if target is None:
                    self._missing()
                    return
                self._file(target)
                return
            if path == "/api/meta":
                self._json(200, store.meta())
                return
            if path == "/api/live":
                self._json(200, store.live())
                return
            if path == "/api/analytics":
                self._json(200, store.analytics(query_from_path(self.path)))
                return
            if path == "/api/trades":
                self._json(200, store.trades(query_from_path(self.path)))
                return
            if path == "/api/trades.csv":
                body = store.export_csv(query_from_path(self.path)).encode("utf-8")
                self._send(200, "text/csv; charset=utf-8", body, extra={"Content-Disposition": 'attachment; filename="polybtc-trades.csv"'})
                return
            if path == "/api/skips":
                self._json(200, store.skips(query_from_path(self.path)))
                return
            self._missing()

        def _file(self, path: Path) -> None:
            try:
                body = path.read_bytes()
            except OSError:
                self._missing()
                return
            kind = _MIME.get(path.suffix.lower(), "application/octet-stream")
            self._send(200, kind, body)

        def _json(self, code: int, obj) -> None:
            try:
                body = json.dumps(obj, allow_nan=False, separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError):
                log.exception("dashboard JSON encode failed")
                body = b'{"ok":false,"error":"request failed","orders":"not sent"}'
                code = 500
            self._send(code, "application/json; charset=utf-8", body)

        def _missing(self) -> None:
            try:
                self.send_error(404)
            except _CLIENT_DISCONNECT as exc:
                self._client_left(exc)

        def _send(self, code: int, kind: str, body: bytes, extra: dict | None = None) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)
            except _CLIENT_DISCONNECT as exc:
                self._client_left(exc)

        def _client_left(self, exc: BaseException) -> None:
            self.close_connection = True
            log.debug("client closed the dashboard connection (%s)", type(exc).__name__)

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except _CLIENT_DISCONNECT as exc:
                self._client_left(exc)

        def log_message(self, fmt, *args):
            return

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only polybtc dashboard. Does not trade.")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind address. Default 127.0.0.1.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port. Default 8766.")
    args = parser.parse_args(argv)
    if args.port < 1 or args.port > 65535:
        print("Port must be from 1 to 65535.", file=sys.stderr)
        return 2
    warning = bind_warning(args.host)
    if warning:
        print(warning, file=sys.stderr)
    store = Store(ROOT)
    try:
        server = serve(store, args.host, args.port)
    except OSError as exc:
        print(f"Could not bind {args.host}:{args.port} ({exc.__class__.__name__}: {exc}).", file=sys.stderr)
        return 1
    shown = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    print(f"http://{shown}:{args.port}/  (read-only; Ctrl+C stops the dashboard)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
