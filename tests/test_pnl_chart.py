"""PnL math, official CSV rows, stale reads, and the headless web chart."""
import json
import logging
import threading
import time
import urllib.request
import warnings
from datetime import datetime
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")

import pnl_chart
from pnl_chart import Book, Trade, build_summary, cumulative, current_streak, drawdowns, filter_trades, parse_trades, unrealized_from_state

LA = ZoneInfo("America/Los_Angeles")
NY = ZoneInfo("America/New_York")
HEADER = (
    "entry_time_la,settle_time_la,slug,side,ask_vwap,best_ask,fee_usd,fee_per_share,fair_prob,edge,"
    "shares,cost_usd,price_to_beat,final_price,result,pnl_usd,settle_source,secs_left_at_entry,sigma_ann,partial\n"
)


def _row(entry, settle, result, pnl, source="gamma_official", slug="btc-updown-5m-1", side="Up", cost="15", fee="0.40"):
    return (
        f"{entry},{settle},{slug},{side},0.5,0.5,{fee},0.02,0.6,0.08,30,{cost},1,2,"
        f"{result},{pnl},{source},20,0.5,False\n"
    )


def _trade(iso, pnl, result, cost=15.0, fee=0.4):
    return Trade(datetime.fromisoformat(iso), pnl, fee, cost, result, "btc-updown-5m-1", "Up")


def test_cumulative_drawdown_and_streak():
    curve = cumulative([4.5, -8.2, 6.0])
    assert curve == [4.5, -3.7, 2.3] or [round(value, 10) for value in curve] == [4.5, -3.7, 2.3]
    downs = drawdowns([4.5, -3.7, 2.3])
    assert [round(value, 10) for value in downs] == [0.0, 8.2, 2.2]
    assert round(max(drawdowns(curve)), 10) == 8.2
    assert current_streak(["WIN", "WIN", "LOSS", "LOSS"]) == (2, "LOSS")
    assert current_streak([]) == (0, "")


def test_csv_keeps_official_rows_and_replaces_duplicates():
    text = HEADER + _row(
        "2026-11-10T10:00:00-08:00", "2026-11-10T10:05:00-08:00", "UNKNOWN", "-15", "rtds_twap60_feed",
    ) + _row(
        "2026-11-10T10:10:00-08:00", "2026-11-10T10:15:00-08:00", "LOSS", "-9", "rtds_twap60_feed",
    ) + _row(
        "2026-11-10T11:00:00-08:00", "2026-11-10T11:05:00-08:00", "WIN", "4",
    ) + _row(
        "2026-11-10T11:00:00-08:00", "2026-11-10T11:06:00-08:00", "WIN", "5",
    )
    text = text.replace("\n", "\r\n")
    trades = parse_trades(text, LA)
    assert len(trades) == 1
    assert trades[0].pnl == 5
    assert trades[0].result == "WIN"


def test_day_filter_uses_the_config_timezone():
    late = _trade("2026-11-11T22:30:00-08:00", 3, "WIN")
    morning = _trade("2026-11-11T09:00:00-08:00", -2, "LOSS")
    assert [trade.pnl for trade in filter_trades([morning, late], LA, day=datetime(2026, 11, 11).date())] == [-2, 3]
    assert [trade.pnl for trade in filter_trades([morning, late], NY, day=datetime(2026, 11, 12).date())] == [3]
    assert [trade.pnl for trade in filter_trades([morning, late], LA, since=datetime(2026, 11, 11).date())] == [-2, 3]


def test_summary_and_unrealized_marks():
    trades = [
        _trade("2026-11-10T10:00:00-08:00", 4.5, "WIN", cost=15, fee=0.4),
        _trade("2026-11-10T10:05:00-08:00", -8.2, "LOSS", cost=15, fee=0.3),
        _trade("2026-11-10T10:10:00-08:00", 6.0, "WIN", cost=15, fee=0.5),
    ]
    summary = build_summary(Book(trades=trades, state_mtime=1_000), LA, "America/Los_Angeles", now=1_001)
    assert round(summary.net, 10) == 2.3
    assert summary.fees == 1.2
    assert summary.stake == 45
    assert summary.wins == 2 and summary.losses == 1
    assert summary.win_rate == 2 / 3
    assert abs(summary.roi - (2.3 / 45)) < 1e-12
    assert summary.max_drawdown == 8.2
    assert (summary.streak_count, summary.streak_result) == (1, "WIN")
    assert summary.stale is False
    state = {
        "eval": {"slug": "btc-updown-5m-1", "sides": {"Up": {"bid": 0.6}, "Down": {"bid": 0.4}}},
        "open_positions": [
            {"slug": "btc-updown-5m-1", "side": "Up", "shares": 10, "cost_usd": 4, "fee_usd": 0.2},
            {"slug": "btc-updown-5m-9", "side": "Down", "shares": 10, "cost_usd": 5, "fee_usd": 0.2},
        ],
        "updated_la": "2026-11-10T10:10:00-08:00",
    }
    unrealized, marked, unmarked = unrealized_from_state(state)
    assert marked == 1 and unmarked == 1
    assert abs(unrealized - (10 * 0.6 - 4 - 0.2)) < 1e-12
    stale = build_summary(Book(trades=trades, state=state, state_mtime=1_000), LA, "America/Los_Angeles", now=1_020)
    assert stale.stale is True
    assert "age" in stale.stale_reason


def test_locked_read_retries_and_keeps_last_good(tmp_path, monkeypatch):
    csv_path = tmp_path / "trades.csv"
    state_path = tmp_path / "state.json"
    csv_path.write_text(HEADER + _row(
        "2026-11-10T11:00:00-08:00", "2026-11-10T11:05:00-08:00", "WIN", "4",
    ), encoding="utf-8")
    state_path.write_text(json.dumps({"updated_la": "2026-11-10T11:05:00-08:00", "open_positions": []}), encoding="utf-8")
    book = Book()
    book.refresh(csv_path, state_path, LA, sleep=lambda _seconds: None)
    assert len(book.trades) == 1

    def locked(path, retries=6, sleep=None):
        raise PermissionError("busy")

    monkeypatch.setattr(pnl_chart, "read_bytes", locked)
    book.refresh(csv_path, state_path, LA, sleep=lambda _seconds: None)
    assert book.using_last_good is True
    assert len(book.trades) == 1
    monkeypatch.undo()
    calls = {"n": 0}
    real = pnl_chart.Path.read_bytes

    def flaky(self):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("busy")
        return real(self)

    monkeypatch.setattr(pnl_chart.Path, "read_bytes", flaky)
    assert pnl_chart.read_bytes(csv_path, retries=4, sleep=lambda _seconds: None).startswith(b"entry")
    assert calls["n"] == 3


def test_png_and_local_page_do_not_trade(tmp_path):
    trades = [
        _trade("2026-11-10T10:00:00-08:00", 4.5, "WIN"),
        _trade("2026-11-10T10:05:00-08:00", -8.2, "LOSS"),
        _trade("2026-11-11T09:00:00-08:00", 3.0, "WIN", cost=12, fee=0.2),
    ]
    summary = build_summary(Book(trades=trades, state_mtime=time_now()), LA, "America/Los_Angeles", now=time_now())
    png = pnl_chart.render_png(summary, LA)
    assert png.startswith(b"\x89PNG")
    out = tmp_path / "pnl.png"
    pnl_chart.save_png(summary, LA, out)
    assert out.read_bytes().startswith(b"\x89PNG")
    server = pnl_chart.serve(lambda: summary, LA, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/pnl.png", timeout=5) as response:
            body = response.read()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
            page = response.read().decode("utf-8")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert body.startswith(b"\x89PNG")
    assert "does not send orders" in page
    source = (pnl_chart.ROOT / "pnl_chart.py").read_text(encoding="utf-8")
    assert "load_env_file" not in source
    assert "os.environ" not in source


def time_now():
    return 1_700_000_000.0


def _chart_summary():
    trades = [
        _trade("2026-11-10T10:00:00-08:00", 4.5, "WIN"),
        _trade("2026-11-10T10:05:00-08:00", -8.2, "LOSS"),
    ]
    return build_summary(Book(trades=trades, state_mtime=time_now()), LA, "America/Los_Angeles", now=time_now())


def _web_handler(server, path):
    handler = server.RequestHandlerClass.__new__(server.RequestHandlerClass)
    handler.path = path
    handler.close_connection = False
    handler.events = []

    def send_response(code, message=None):
        handler.events.append(("status", code))

    def send_header(key, value):
        handler.events.append(("header", key))

    def end_headers():
        handler.events.append(("end",))

    handler.send_response = send_response
    handler.send_header = send_header
    handler.end_headers = end_headers
    return handler


class _Body:
    def __init__(self, raise_after=None):
        self.chunks = []
        self.raise_after = raise_after

    def write(self, data):
        blob = bytes(data)
        self.chunks.append(blob)
        if self.raise_after is not None:
            raise self.raise_after(10053, "An established connection was aborted")
        return len(blob)


def test_render_png_closes_figures_and_does_not_use_pyplot(monkeypatch):
    import matplotlib
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    summary = _chart_summary()
    before = list(plt.get_fignums())
    closed = []
    real_close = plt.close

    def spy(fig=None):
        assert isinstance(getattr(fig, "canvas", None), FigureCanvasAgg)
        assert list(plt.get_fignums()) == before
        closed.append(fig)
        return real_close(fig)

    def forbid_figure(*args, **kwargs):
        raise AssertionError("web rendering must not call pyplot.figure")

    monkeypatch.setattr(plt, "close", spy)
    monkeypatch.setattr(plt, "figure", forbid_figure)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for _ in range(21):
            png = pnl_chart.render_png(summary, LA)
            assert png.startswith(b"\x89PNG")
    assert len(closed) == 21
    assert list(plt.get_fignums()) == before
    assert matplotlib.get_backend().lower() == "agg"
    assert not any("More than 20 figures" in str(item.message) for item in caught)

    def boom(fig, summary, tz):
        raise RuntimeError("draw failed")

    monkeypatch.setattr(pnl_chart, "draw", boom)
    try:
        pnl_chart.render_png(summary, LA)
    except RuntimeError as exc:
        assert str(exc) == "draw failed"
    else:
        raise AssertionError("draw failure should propagate")
    assert len(closed) == 22
    assert list(plt.get_fignums()) == before


def test_aborted_chart_write_is_ignored(caplog):
    summary = _chart_summary()
    server = pnl_chart.serve(lambda: summary, LA, port=0)
    try:
        assert server.server_address[0] == "127.0.0.1"
        with caplog.at_level(logging.DEBUG, logger="pnl_chart"):
            for exc_type in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                handler = _web_handler(server, "/pnl.png?t=1")
                body = _Body(raise_after=exc_type)
                handler.wfile = body
                handler.do_GET()
                assert handler.events[0] == ("status", 200)
                assert ("end",) in handler.events
                assert ("status", 500) not in handler.events
                assert body.chunks and body.chunks[0].startswith(b"\x89PNG")
                assert handler.close_connection is True
    finally:
        server.server_close()
    assert "PnL chart render failed" not in caplog.text
    assert "client closed the chart connection (ConnectionAbortedError)" in caplog.text
    assert "client closed the chart connection (ConnectionResetError)" in caplog.text
    assert "client closed the chart connection (BrokenPipeError)" in caplog.text


def test_request_loop_ignores_a_disconnected_client(monkeypatch):
    server = pnl_chart.serve(lambda: _chart_summary(), LA, port=0)
    try:
        handler = server.RequestHandlerClass.__new__(server.RequestHandlerClass)
        handler.close_connection = False

        def fail(self):
            raise ConnectionAbortedError(10053, "aborted")

        monkeypatch.setattr(pnl_chart.BaseHTTPRequestHandler, "handle_one_request", fail)
        handler.handle_one_request()
        assert handler.close_connection is True
    finally:
        server.server_close()


def test_render_failure_is_a_complete_500(caplog):
    summary = _chart_summary()
    state = {"calls": 0, "headers_at_render": None}

    def load():
        state["calls"] += 1
        state["headers_at_render"] = list(handler.events)
        if state["calls"] == 1:
            raise RuntimeError("bad book")
        return summary

    server = pnl_chart.serve(load, LA, port=0)
    try:
        handler = _web_handler(server, "/pnl.png")
        failed = _Body()
        handler.wfile = failed
        with caplog.at_level(logging.ERROR, logger="pnl_chart"):
            handler.do_GET()
        assert state["headers_at_render"] == []
        assert handler.events[0] == ("status", 500)
        assert ("status", 200) not in handler.events
        written = b"".join(failed.chunks)
        assert written == b"chart render failed\n"
        assert not written.startswith(b"\x89PNG")

        handler = _web_handler(server, "/pnl.png")
        ok = _Body()
        handler.wfile = ok
        handler.do_GET()
        assert ("status", 200) in handler.events
        assert b"".join(ok.chunks).startswith(b"\x89PNG")
    finally:
        server.server_close()
    assert "PnL chart render failed" in caplog.text


def test_rapid_refreshes_reuse_one_png(monkeypatch):
    summary = _chart_summary()
    clock = {"now": 1_000.0}
    calls = {"n": 0}
    monkeypatch.setattr(pnl_chart.time, "monotonic", lambda: clock["now"])

    def fake(summary, tz):
        calls["n"] += 1
        return b"\x89PNG\r\n\x1a\n" + str(calls["n"]).encode()

    monkeypatch.setattr(pnl_chart, "render_png", fake)
    server = pnl_chart.serve(lambda: summary, LA, port=0, interval=5)
    try:
        def fetch(path):
            handler = _web_handler(server, path)
            body = _Body()
            handler.wfile = body
            handler.do_GET()
            assert ("status", 200) in handler.events
            return b"".join(body.chunks)

        first = fetch("/pnl.png?t=1")
        clock["now"] += 1.9
        second = fetch("/pnl.png?t=2")
        assert calls["n"] == 1
        assert first == second
        clock["now"] += 0.1
        third = fetch("/pnl.png?t=3")
        assert calls["n"] == 2
        assert third != first
    finally:
        server.server_close()


def test_overlapping_chart_requests_render_one_at_a_time(monkeypatch):
    summary = _chart_summary()
    state = {"n": 0, "max": 0}
    counter = threading.Lock()

    def slow(summary, tz):
        with counter:
            state["n"] += 1
            state["max"] = max(state["max"], state["n"])
        try:
            time.sleep(0.25)
            return b"\x89PNG\r\n\x1a\n"
        finally:
            with counter:
                state["n"] -= 1

    monkeypatch.setattr(pnl_chart, "render_png", slow)
    server = pnl_chart.serve(lambda: summary, LA, port=0, interval=0)
    errors = []
    try:
        barrier = threading.Barrier(4)

        def once():
            try:
                handler = _web_handler(server, "/pnl.png")
                handler.wfile = _Body()
                barrier.wait(timeout=5)
                handler.do_GET()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=once) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()
    finally:
        server.server_close()
    assert errors == []
    assert state["max"] == 1
