"""Dashboard data layer: ET buckets, ranges, official rows, drawdown, redaction, missing files."""
import json
import logging
import threading
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import dashboard_data
import settlement
from dashboard_data import (
    ET,
    Query,
    Store,
    Trade,
    build_breakdowns,
    build_kpis,
    build_periods,
    drawdown_curve,
    in_bounds,
    official_trades,
    parse_dt,
    parse_trades,
    period_key,
    range_bounds,
    select_trades,
)

LA = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 9, 15, 0, tzinfo=ET)
HEADER = ",".join(settlement.CSV_FIELDS) + "\n"
SECRET = "super-secret-private-key-value"
OTHER_SECRET = "another-secret-value-99"


def _csv_row(entry, settle, result, pnl, source="gamma_official", slug="btc-updown-5m-1", side="Up",
             cost="15", fee="0.40", ask="0.55", edge="0.08", fair="0.62", secs="40"):
    values = {
        "entry_time_la": entry,
        "settle_time_la": settle,
        "slug": slug,
        "side": side,
        "ask_vwap": ask,
        "best_ask": ask,
        "fee_usd": fee,
        "fee_per_share": "0.02",
        "fair_prob": fair,
        "edge": edge,
        "shares": "30",
        "cost_usd": cost,
        "price_to_beat": "100",
        "final_price": "101",
        "result": result,
        "pnl_usd": pnl,
        "settle_source": source,
        "secs_left_at_entry": secs,
        "sigma_ann": "0.5",
        "partial": "False",
    }
    return ",".join(values.get(name, "") for name in settlement.CSV_FIELDS) + "\n"


def _trade(iso, pnl, result, **kwargs):
    moment = parse_dt(iso)
    entry = parse_dt(kwargs.get("entry", iso))
    return Trade(
        id=kwargs.get("id", f"{iso}|{result}|{pnl}"),
        entry=entry,
        settle=moment,
        pnl=pnl,
        fee=kwargs.get("fee", 0.4),
        cost=kwargs.get("cost", 15.0),
        result=result,
        slug=kwargs.get("slug", "btc-updown-5m-1"),
        side=kwargs.get("side", "Up"),
        ask=kwargs.get("ask", 0.55),
        edge=kwargs.get("edge", 0.08),
        fair=kwargs.get("fair", 0.62),
        shares=kwargs.get("shares", 27.0),
        secs_left=kwargs.get("secs_left", 40.0),
        official=kwargs.get("official", True),
        fields={"slug": kwargs.get("slug", "btc-updown-5m-1")},
    )


def _pnls(preset, trades, start=None, end=None):
    bound_start, bound_end = range_bounds(preset, start, end, NOW)
    chosen = select_trades(trades, bound_start, bound_end)
    return sorted(trade.pnl for trade in chosen)


def test_et_aggregation_converts_pacific_evening_to_the_next_eastern_day():
    moment = parse_dt("2026-11-11T22:30:00-08:00")
    assert moment.astimezone(ET).date().isoformat() == "2026-11-12"
    assert moment.astimezone(ET).hour == 1
    assert period_key(moment, "hour") == "2026-11-12 01:00"
    assert period_key(moment, "day") == "2026-11-12"
    assert period_key(moment, "week") == "2026-11-09"
    assert period_key(moment, "month") == "2026-11"
    assert moment.astimezone(ET).strftime("%A") == "Thursday"

    trade = _trade("2026-11-11T22:30:00-08:00", 3, "WIN", entry="2026-11-11T22:28:00-08:00", secs_left=120)
    periods = {row["key"]: row for row in build_periods([trade], "hour", None, None)}
    assert periods["2026-11-12 01:00"]["pnl"] == 3
    assert periods["2026-11-12 01:00"]["trades"] == 1
    daily = {row["key"]: row for row in build_periods([trade], "day", None, None)}
    assert list(daily) == ["2026-11-12"]
    weekly = build_periods([trade], "week", None, None)
    assert weekly[0]["key"] == "2026-11-09"
    monthly = build_periods([trade], "month", None, None)
    assert monthly[0]["key"] == "2026-11"

    today_start, today_end = range_bounds("today", None, None, datetime(2026, 11, 12, 15, tzinfo=ET))
    assert in_bounds(moment, today_start, today_end)
    morning_pacific = parse_dt("2026-11-11T09:00:00-08:00")
    assert not in_bounds(morning_pacific, today_start, today_end)
    assert morning_pacific.astimezone(LA).date().isoformat() == "2026-11-11"


def test_range_presets_use_eastern_calendar_days():
    trades = [
        _trade("2026-12-09T10:00:00-05:00", 2, "WIN"),
        _trade("2026-12-08T10:00:00-05:00", -1, "LOSS"),
        _trade("2026-12-07T10:00:00-05:00", 3, "WIN"),
        _trade("2026-12-06T10:00:00-05:00", 4, "WIN"),
        _trade("2026-12-01T10:00:00-05:00", -5, "LOSS"),
        _trade("2026-11-01T10:00:00-05:00", 8, "WIN"),
    ]
    assert _pnls("today", trades) == [2]
    assert _pnls("yesterday", trades) == [-1]
    assert _pnls("7d", trades) == [-1, 2, 3, 4]
    assert _pnls("30d", trades) == [-5, -1, 2, 3, 4]
    assert _pnls("week", trades) == [-1, 2, 3]
    assert _pnls("month", trades) == [-5, -1, 2, 3, 4]
    assert _pnls("all", trades) == [-5, -1, 2, 3, 4, 8]
    assert _pnls("custom", trades, "2026-11-01", "2026-11-01") == [8]
    assert _pnls("custom", trades, "2026-12-06", "2026-12-07") == [3, 4]
    with pytest.raises(ValueError):
        range_bounds("custom", "2026-12-09", "2026-12-01", NOW)
    with pytest.raises(ValueError):
        range_bounds("custom", None, None, NOW)
    with pytest.raises(ValueError):
        range_bounds("fortnight", None, None, NOW)


def test_drawdown_peak_and_percent():
    curve, downs, max_dd, max_pct = drawdown_curve([4.5, -8.2, 6.0])
    assert curve == pytest.approx([4.5, -3.7, 2.3])
    assert downs == pytest.approx([0.0, 8.2, 2.2])
    assert max_dd == pytest.approx(8.2)
    assert max_pct == pytest.approx(8.2 / 4.5)
    flat, flat_downs, flat_max, flat_pct = drawdown_curve([-1.0, -1.0])
    assert flat == pytest.approx([-1.0, -2.0])
    assert flat_downs == pytest.approx([1.0, 2.0])
    assert flat_max == pytest.approx(2.0)
    assert flat_pct is None


def test_kpis_win_rate_factor_expectancy_and_streaks():
    trades = [
        _trade("2026-11-10T10:00:00-05:00", 4.5, "WIN", cost=15, fee=0.4, id="a"),
        _trade("2026-11-10T10:05:00-05:00", -8.2, "LOSS", cost=15, fee=0.3, id="b"),
        _trade("2026-11-10T10:10:00-05:00", 6.0, "WIN", cost=15, fee=0.5, id="c", slug="btc-updown-5m-9"),
    ]
    kpis = build_kpis(trades)
    assert kpis["net"] == pytest.approx(2.3)
    assert kpis["trades"] == 3
    assert kpis["wins"] == 2 and kpis["losses"] == 1
    assert kpis["fees"] == pytest.approx(1.2)
    assert kpis["stake"] == 45
    assert kpis["win_rate"] == pytest.approx(2 / 3)
    assert kpis["roi"] == pytest.approx(2.3 / 45)
    assert kpis["avg_win"] == pytest.approx(5.25)
    assert kpis["avg_loss"] == pytest.approx(-8.2)
    assert kpis["profit_factor"] == pytest.approx(10.5 / 8.2)
    assert kpis["profit_factor_infinite"] is False
    assert kpis["expectancy"] == pytest.approx(2.3 / 3)
    assert kpis["max_drawdown"] == pytest.approx(8.2)
    assert kpis["max_drawdown_pct"] == pytest.approx(8.2 / 4.5)
    assert kpis["max_win"]["pnl"] == pytest.approx(6.0)
    assert kpis["max_win"]["slug"] == "btc-updown-5m-9"
    assert kpis["max_loss"]["pnl"] == pytest.approx(-8.2)
    assert kpis["streak"]["label"] == "1 win"
    assert kpis["breakeven_win_rate"] == pytest.approx(8.2 / (5.25 + 8.2))
    assert kpis["win_rate_edge"] == pytest.approx(kpis["win_rate"] - kpis["breakeven_win_rate"])

    streaked = [
        _trade("2026-11-10T11:00:00-05:00", 1, "WIN"),
        _trade("2026-11-10T11:05:00-05:00", 1, "WIN"),
        _trade("2026-11-10T11:10:00-05:00", -1, "LOSS"),
    ]
    later = build_kpis(streaked)
    assert later["streak"]["label"] == "1 loss"
    assert later["longest_win_streak"] == 2
    assert later["longest_loss_streak"] == 1
    only_wins = build_kpis([_trade("2026-11-10T12:00:00-05:00", 2, "WIN", cost=10, fee=0, shares=20)])
    assert only_wins["profit_factor_infinite"] is True
    assert only_wins["max_loss"] is None
    assert only_wins["breakeven_win_rate"] == pytest.approx(10 / 20)


def test_official_filter_drops_feed_rows_and_keeps_the_later_official_row():
    text = HEADER + _csv_row(
        "2026-11-10T10:00:00-05:00", "2026-11-10T10:05:00-05:00", "UNKNOWN", "-15", "rtds_twap60_feed",
    ) + _csv_row(
        "2026-11-10T10:10:00-05:00", "2026-11-10T10:15:00-05:00", "LOSS", "-9", "rtds_twap60_feed", slug="btc-updown-5m-2",
    ) + _csv_row(
        "2026-11-10T11:00:00-05:00", "2026-11-10T11:05:00-05:00", "WIN", "4", slug="btc-updown-5m-3",
    ) + _csv_row(
        "2026-11-10T11:00:00-05:00", "2026-11-10T11:06:00-05:00", "WIN", "5", slug="btc-updown-5m-3",
    )
    text = text.replace("\n", "\r\n")
    parsed = parse_trades(text)
    official = official_trades(parsed.trades)
    assert len(parsed.trades) == 3
    assert [trade.pnl for trade in official] == [5]
    assert official[0].result == "WIN"
    assert official[0].official is True
    assert {trade.result for trade in parsed.trades if not trade.official} == {"UNKNOWN", "LOSS"}
    kpis = build_kpis(official)
    assert kpis["net"] == 5
    assert kpis["trades"] == 1


def test_breakdowns_use_entry_clock_and_named_buckets():
    trade = _trade(
        "2026-12-09T14:10:00-05:00", 2, "WIN",
        entry="2026-12-09T09:10:00-05:00",
        ask=0.61, edge=0.07, fair=0.72, secs_left=90, cost=20, side="Down",
    )
    boards = build_breakdowns([trade], [15, 20, 25])
    assert boards["side"][0]["key"] == "Down"
    assert boards["side"][0]["pnl"] == 2
    assert boards["entry_price"][5]["key"] == "0.60–0.65"
    assert boards["entry_price"][5]["trades"] == 1
    assert boards["edge"][3]["key"] == "0.05–0.08"
    assert boards["edge"][3]["trades"] == 1
    assert boards["fair"][4]["key"] == "0.70–0.80"
    assert boards["fair"][4]["trades"] == 1
    assert next(row for row in boards["time_to_expiry"] if row["key"] == "1–2m")["trades"] == 1
    assert next(row for row in boards["hour"] if row["key"] == "09")["trades"] == 1
    assert next(row for row in boards["hour"] if row["key"] == "14")["trades"] == 0
    assert next(row for row in boards["weekday"] if row["key"] == "Wednesday")["trades"] == 1
    assert next(row for row in boards["stake_rung"] if row["key"] == "$20")["trades"] == 1
    assert boards["fees"]["total"] == pytest.approx(0.4)
    assert len(boards["hour"]) == 24
    assert len(boards["weekday"]) == 7


def test_missing_files_are_empty_and_named(tmp_path):
    store = Store(tmp_path, sleep=lambda _seconds: None)
    data = store.analytics(Query(preset="all", group="day"), now=NOW)
    assert data["ok"] is True
    assert data["orders"] == "not sent"
    assert data["kpis"]["trades"] == 0
    assert data["kpis"]["net"] == 0
    assert data["kpis"]["max_drawdown"] == 0
    assert data["curve"] == []
    assert data["files"]["trades_csv"]["exists"] is False
    assert data["files"]["state_json"]["exists"] is False
    assert data["files"]["events_jsonl"]["exists"] is False
    assert data["files"]["config"]["exists"] is False
    live = store.live(now=NOW)
    assert live["missing"] is True
    assert live["fresh"] is False
    assert live["orders"] == "not sent"
    assert live["sides"] == []
    skips = store.skips(Query(preset="all"), now=NOW)
    assert skips["files"]["events_jsonl"]["exists"] is False
    assert skips["files"]["skips_jsonl"]["exists"] is False
    assert skips["lines"] == 0
    assert skips["counts"]["price_floor"] == 0
    assert skips["counts"]["price_cap"] == 0


def test_redaction_strips_secret_keys_and_copied_values(tmp_path):
    secret_config = (
        f'private_key = "{SECRET}"\n'
        "[app]\n"
        f'timezone = "token {SECRET}"\n'
        'log_dir = "logs"\n'
        "[live]\n"
        "enabled = false\n"
        f'api_secret = "{OTHER_SECRET}"\n'
    )
    (tmp_path / "config.toml").write_text(secret_config, encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "state.json").write_text(json.dumps({
        "private_key": SECRET,
        "api_secret": OTHER_SECRET,
        "mode": "paper",
        "kill": False,
        "feed_status": f"status {SECRET}",
        "updated_la": "2026-12-09T10:00:00-05:00",
        "eval": {"slug": "btc-updown-5m-1", "secs_left": 12, "spot": 100, "twap": 100, "K": 99,
                 "sigma_ann": 0.4, "method": "gbm_twap", "feed_lag": 1.2, "sides": {}, "blocked": []},
    }), encoding="utf-8")
    (logs / "ladder_start.json").write_text(json.dumps({
        "start_ts": 1,
        "passphrase": OTHER_SECRET,
        "note": f"keep {SECRET}",
    }), encoding="utf-8")
    env = tmp_path / ".env"
    env.write_text(f"POLYMARKET_PRIVATE_KEY={SECRET}\n", encoding="utf-8")
    seen = []
    real = dashboard_data.read_bytes

    def spy(path, *args, **kwargs):
        seen.append(path.name)
        return real(path, *args, **kwargs)

    store = Store(tmp_path, sleep=lambda _seconds: None)
    dashboard_data.read_bytes = spy
    try:
        meta = store.meta(now=NOW)
        live = store.live(now=NOW)
    finally:
        dashboard_data.read_bytes = real
    blob = json.dumps({"meta": meta, "live": live})
    assert SECRET not in blob
    assert OTHER_SECRET not in blob
    assert "private_key" not in blob
    assert "api_secret" not in blob
    assert "passphrase" not in blob
    assert "[redacted]" in blob
    assert meta["config"]["live_enabled"] is False
    assert meta["orders"] == "not sent"
    assert live["mode"] == "paper"
    assert live["slug"] == "btc-updown-5m-1"
    assert ".env" not in seen
    source = (__import__("pathlib").Path(__file__).resolve().parents[1] / "dashboard_data.py").read_text(encoding="utf-8")
    assert "load_env_file" not in source
    assert "os.environ" not in source


def test_parse_cache_and_last_good_read(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    path = logs / "trades.csv"
    path.write_text(HEADER + _csv_row(
        "2026-11-10T10:00:00-05:00", "2026-11-10T10:05:00-05:00", "WIN", "4",
    ), encoding="utf-8")
    store = Store(tmp_path, sleep=lambda _seconds: None)
    first = store.analytics(Query(preset="all"), now=NOW)
    assert first["kpis"]["trades"] == 1
    assert first["kpis"]["net"] == 4
    calls = {"n": 0}
    real = dashboard_data.parse_trades

    def wrapped(text):
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(dashboard_data, "parse_trades", wrapped)
    second = store.analytics(Query(preset="all"), now=NOW)
    assert calls["n"] == 0
    assert second["kpis"]["net"] == 4
    path.write_text(HEADER + _csv_row(
        "2026-11-10T10:00:00-05:00", "2026-11-10T10:05:00-05:00", "WIN", "4",
    ) + _csv_row(
        "2026-11-10T12:00:00-05:00", "2026-11-10T12:05:00-05:00", "LOSS", "-3", slug="btc-updown-5m-8",
    ), encoding="utf-8")
    third = store.analytics(Query(preset="all"), now=NOW)
    assert calls["n"] == 1
    assert third["kpis"]["trades"] == 2
    assert third["kpis"]["net"] == 1

    def locked(path, retries=6, sleep=None):
        raise PermissionError("busy")

    import os
    import time
    os.utime(path, (time.time() + 30, time.time() + 30))
    monkeypatch.setattr(dashboard_data, "read_bytes", locked)
    kept = store.analytics(Query(preset="all"), now=NOW)
    assert kept["kpis"]["trades"] == 2
    assert kept["files"]["trades_csv"]["using_last_good"] is True


def test_events_tail_partial_line_and_skip_reasons(tmp_path):
    logs = tmp_path / "logs"
    events = logs / "events"
    events.mkdir(parents=True)
    path = logs / "events.jsonl"
    path.write_bytes(
        b'{"type":"window_final","ts_la":"2026-12-09T10:00:00-05:00","slug":"btc-updown-5m-1"}\n'
        b'{"type":"skip","reason":"edge","ts_la":"2026-12-09T10:01:00-05:00","slug":"btc-updown-5m-1","side":"Up"}\n'
        b'{"type":"ladder","event":"skip","reasons":["insufficient_depth"],"ts_la":"2026-12-09T10:02:00-05:00","side":"Down"}\n'
        b'{"type":"anomaly","kind":"feed_gap","ts_la":"2026-12-09T10:03:00-05:00"}\n'
        b'{"type":"skip","reason":"pri'
    )
    (events / "skips.jsonl").write_text(
        '{"type":"skip","reason":"price_floor","reasons":["price_floor"],"ts_la":"2026-12-09T09:00:00-05:00","side":"Up"}\n',
        encoding="utf-8",
    )
    store = Store(tmp_path, sleep=lambda _seconds: None)
    first = store.skips(Query(preset="today"), now=NOW)
    assert first["counts"]["edge"] == 1
    assert first["counts"]["insufficient_depth"] == 1
    assert first["counts"]["price_floor"] == 1
    assert first["counts"]["price_cap"] == 0
    assert "window_final" not in first["counts"]
    assert first["lines"] == 3
    types = {row["type"]: row["count"] for row in first["event_types"]}
    assert types["window_final"] == 1
    assert types["anomaly:feed_gap"] == 1
    with path.open("ab") as handle:
        handle.write(b'ce_floor","ts_la":"2026-12-09T10:04:00-05:00"}\n')
    second = store.skips(Query(preset="today"), now=NOW)
    assert second["counts"]["price_floor"] == 2
    assert second["counts"]["edge"] == 1
    assert second["lines"] == 4
    yesterday = store.skips(Query(preset="yesterday"), now=NOW)
    assert yesterday["lines"] == 0
    assert yesterday["counts"]["price_floor"] == 0


def test_bind_warning_and_local_hosts():
    import dashboard

    assert dashboard.host_is_local("127.0.0.1")
    assert dashboard.host_is_local("localhost")
    assert dashboard.host_is_local("::1")
    assert dashboard.host_is_local("127.0.0.2")
    assert not dashboard.host_is_local("0.0.0.0")
    assert not dashboard.host_is_local("192.168.1.10")
    assert dashboard.bind_warning("127.0.0.1") is None
    warning = dashboard.bind_warning("0.0.0.0")
    assert warning.startswith("WARNING:")
    assert "does not place orders" in warning
    source = Path(dashboard.__file__).read_text(encoding="utf-8")
    assert "load_env_file" not in source
    assert "os.environ" not in source
    assert "import bot" not in source
    assert "import live_exec" not in source
    page = (Path(dashboard.__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")
    assert "does not place orders" in page
    assert "/static/vendor/echarts.min.js" in page
    assert "cdn." not in page.lower()
    vendor = Path(dashboard.__file__).resolve().parent / "static" / "vendor" / "echarts.min.js"
    raw = vendor.read_bytes()
    assert len(raw) > 100_000
    assert b"Apache" in raw
    assert b"heatmap" in raw


def test_server_is_read_only_and_serves_the_page(tmp_path):
    import dashboard

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "trades.csv").write_text(HEADER + _csv_row(
        "2026-12-09T10:00:00-05:00", "2026-12-09T10:05:00-05:00", "WIN", "4",
    ), encoding="utf-8")
    store = Store(tmp_path, sleep=lambda _seconds: None)
    server = dashboard.serve(store, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        assert server.server_address[0] == "127.0.0.1"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
            page = response.read().decode("utf-8")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/analytics?preset=all", timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/live", timeout=5) as response:
            live = json.loads(response.read().decode("utf-8"))
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/js/main.js", timeout=5) as response:
            script = response.read().decode("utf-8")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/analytics?preset=nope", timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            payload = json.loads(exc.read().decode("utf-8"))
            assert payload["ok"] is False
            assert payload["orders"] == "not sent"
        else:
            raise AssertionError("a bad range should be a 400")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/static/../dashboard.py", timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("paths outside static/ must not be served")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert "does not place orders" in page
    assert "echarts.min.js" in page
    assert body["orders"] == "not sent"
    assert body["kpis"]["net"] == 4
    assert body["kpis"]["trades"] == 1
    assert live["missing"] is True
    assert live["orders"] == "not sent"
    assert "load_env_file" not in script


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


def test_aborted_dashboard_write_is_ignored(tmp_path, caplog):
    import dashboard

    server = dashboard.serve(Store(tmp_path, sleep=lambda _seconds: None), port=0)
    try:
        with caplog.at_level(logging.DEBUG, logger="dashboard"):
            for exc_type in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                handler = _web_handler(server, "/api/meta")
                handler.wfile = _Body(raise_after=exc_type)
                handler.do_GET()
                assert handler.events[0] == ("status", 200)
                assert ("status", 500) not in handler.events
                assert handler.close_connection is True
    finally:
        server.server_close()
    assert "request failed" not in caplog.text
    assert "client closed the dashboard connection (ConnectionAbortedError)" in caplog.text
