"""Trade mode: schema migration, backfill, inserts, ladder bankroll, and the dashboard filter."""
import csv
import json
import logging
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

import dashboard
import dashboard_data
import ladder
import settlement
import trade_store
from dashboard_data import ET, Query, Store
from live_exec import ExecutionBook

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=ET)
ROOT = Path(__file__).resolve().parents[1]


def _official_csv(path: Path, rows: list[dict]) -> None:
    fields = [
        "entry_time_la", "settle_time_la", "slug", "side", "result", "pnl_usd",
        "cost_usd", "settle_source", "order_id", "mode",
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def test_classify_legacy_mode_uses_only_certain_evidence():
    assert settlement.classify_legacy_mode({"order_id": "oid-1"}) == "live"
    assert settlement.classify_legacy_mode({"tx_hash": "0xabc"}) == "live"
    assert settlement.classify_legacy_mode({"transaction_hash": "0xabc"}) == "live"
    assert settlement.classify_legacy_mode({"intent_id": "abc"}) == "live"
    assert settlement.classify_legacy_mode({"type": "paper_entry", "slug": "s"}) == "paper"
    assert settlement.classify_legacy_mode({"type": "paper_settle"}) == "paper"
    assert settlement.classify_legacy_mode({"type": "live_submit"}) == "unknown"
    assert settlement.classify_legacy_mode({"type": "live_settle", "order_id": "oid-2"}) == "live"
    assert settlement.classify_legacy_mode({"type": "paper_entry", "order_id": "oid-3"}) == "unknown"
    assert settlement.classify_legacy_mode({"slug": "s", "side": "Up"}) == "unknown"
    assert settlement.classify_legacy_mode({"mode": "paper"}) == "paper"
    assert settlement.classify_legacy_mode({"mode": "paper", "order_id": "oid-4"}) == "unknown"
    assert settlement.classify_legacy_mode({}, {"paper": True}) == "paper"
    assert settlement.classify_legacy_mode({}, {"exchange_id": True}) == "live"
    assert settlement.classify_legacy_mode({}, {"paper": True, "live_order": True}) == "unknown"
    # A stored label is sticky. The classifier itself still reports the conflict.
    sticky = {"mode": "unknown", "order_id": "oid-5"}
    assert settlement.classify_legacy_mode(sticky) == "live"
    assert settlement.mode_for_stored_row(sticky) == "unknown"
    assert settlement.mode_for_new_row({}) == "unknown"
    assert settlement.mode_for_new_row({"order_id": "oid-6"}) == "live"
    assert settlement.mode_for_new_row({"mode": "paper"}) == "paper"


def test_migration_upgrades_an_old_database_and_is_idempotent(tmp_path):
    db = tmp_path / "trades.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE trades (
            id INTEGER PRIMARY KEY,
            slug TEXT,
            side TEXT,
            entry_time_la TEXT,
            pnl_usd TEXT,
            result TEXT,
            settle_source TEXT,
            order_id TEXT,
            tx_hash TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE positions (
            id INTEGER PRIMARY KEY,
            slug TEXT,
            side TEXT,
            entry_time_la TEXT,
            entry_ts TEXT,
            order_id TEXT,
            payload TEXT
        )"""
    )
    conn.execute(
        "INSERT INTO trades (slug, side, entry_time_la, pnl_usd, result, settle_source, order_id) "
        "VALUES ('btc-updown-5m-1', 'Up', '2026-01-02T00:00:00-05:00', '10', 'WIN', 'gamma_official', 'oid-live')"
    )
    conn.execute(
        "INSERT INTO trades (slug, side, entry_time_la, pnl_usd, result, settle_source) "
        "VALUES ('btc-updown-5m-2', 'Down', '2026-01-02T00:05:00-05:00', '3', 'WIN', 'gamma_official')"
    )
    conn.execute(
        "INSERT INTO positions (slug, side, entry_time_la, entry_ts, order_id, payload) "
        "VALUES ('btc-updown-5m-3', 'Up', '2026-01-02T00:10:00-05:00', '9', 'oid-open', '{}')"
    )
    conn.execute(
        "INSERT INTO positions (slug, side, entry_time_la, entry_ts, payload) "
        "VALUES ('btc-updown-5m-4', 'Down', '2026-01-02T00:15:00-05:00', '8', '{}')"
    )
    conn.commit()
    conn.close()

    conn = trade_store.connect(db)
    try:
        first = trade_store.migrate(conn)
        conn.commit()
        assert first["rebuilt"] == ["trades", "positions"]
        trades = {
            row["entry_time_la"]: row["mode"]
            for row in conn.execute("SELECT entry_time_la, mode FROM trades")
        }
        assert trades["2026-01-02T00:00:00-05:00"] == "live"
        assert trades["2026-01-02T00:05:00-05:00"] == "unknown"
        positions = {
            row["entry_time_la"]: row["mode"]
            for row in conn.execute("SELECT entry_time_la, mode FROM positions")
        }
        assert positions["2026-01-02T00:10:00-05:00"] == "live"
        assert positions["2026-01-02T00:15:00-05:00"] == "unknown"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO trades (slug, side, entry_time_la, entry_ts, mode) "
                "VALUES ('x', 'Up', 't', '', 'sideways')"
            )
        conn.rollback()
        second = trade_store.migrate(conn)
        conn.commit()
        assert second["rebuilt"] == []
        again = {
            row["entry_time_la"]: row["mode"]
            for row in conn.execute("SELECT entry_time_la, mode FROM trades")
        }
        assert again == trades
    finally:
        conn.close()


def test_insert_requires_paper_or_live_and_does_not_default(tmp_path):
    db = tmp_path / "trades.db"
    paper_id = trade_store.insert_trade(db, {
        "slug": "btc-updown-5m-p", "side": "Up", "entry_time_la": "2026-02-01T00:00:00-05:00",
        "result": "WIN", "pnl_usd": "4", "settle_source": "gamma_official",
    }, "paper")
    live_id = trade_store.insert_trade(db, {
        "slug": "btc-updown-5m-l", "side": "Down", "entry_time_la": "2026-02-01T00:05:00-05:00",
        "result": "LOSS", "pnl_usd": "-3", "settle_source": "gamma_official", "order_id": "oid-new",
    }, "live")
    with pytest.raises(ValueError):
        trade_store.insert_trade(db, {
            "slug": "btc-updown-5m-u", "side": "Up", "entry_time_la": "2026-02-01T00:10:00-05:00",
        }, "unknown")
    with pytest.raises(ValueError):
        trade_store.insert_trade(db, {
            "slug": "btc-updown-5m-n", "side": "Up", "entry_time_la": "2026-02-01T00:15:00-05:00",
        }, None)
    rows = {row["id"]: row["mode"] for row in trade_store.list_trades(tmp_path)}
    assert rows[paper_id] == "paper"
    assert rows[live_id] == "live"


def test_log_dir_backfill_and_correction_cli(tmp_path):
    log = tmp_path / "logs"
    log.mkdir()
    header = (
        "entry_time_la,settle_time_la,slug,side,ask_vwap,best_ask,fee_usd,fee_per_share,fair_prob,edge,"
        "shares,cost_usd,price_to_beat,final_price,result,pnl_usd,settle_source,secs_left_at_entry,sigma_ann,partial\n"
    )
    (log / "trades.csv").write_text(
        header
        + "2026-03-01T10:00:00-05:00,2026-03-01T10:05:00-05:00,btc-updown-5m-10,Up,0.5,0.5,0.4,0.02,0.6,0.08,30,15,1,2,WIN,4,gamma_official,20,0.5,False\n"
        + "2026-03-01T11:00:00-05:00,2026-03-01T11:05:00-05:00,btc-updown-5m-11,Down,0.5,0.5,0.4,0.02,0.6,0.08,30,15,1,2,LOSS,-3,gamma_official,20,0.5,False\n"
        + "2026-03-01T12:00:00-05:00,2026-03-01T12:05:00-05:00,btc-updown-5m-12,Up,0.5,0.5,0.4,0.02,0.6,0.08,30,15,1,2,WIN,2,gamma_official,20,0.5,False\n",
        encoding="utf-8",
    )
    (log / "trades.jsonl").write_text(
        "\n".join([
            json.dumps({
                "type": "paper_entry", "slug": "btc-updown-5m-10", "side": "Up",
                "entry_time_la": "2026-03-01T10:00:00-05:00",
            }),
            json.dumps({
                "type": "live_settle", "slug": "btc-updown-5m-11", "side": "Down",
                "entry_time_la": "2026-03-01T11:00:00-05:00", "order_id": "oid-filled",
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    summary = trade_store.migrate_log_dir(log)
    assert summary["orders"] == "not sent"
    modes = {row["slug"]: row["mode"] for row in trade_store.list_trades(log)}
    assert modes == {
        "btc-updown-5m-10": "paper",
        "btc-updown-5m-11": "live",
        "btc-updown-5m-12": "unknown",
    }
    again = trade_store.migrate_log_dir(log)
    assert again["csv_changed"] == 0
    assert {row["slug"]: row["mode"] for row in trade_store.list_trades(log)} == modes

    import importlib.util
    spec = importlib.util.spec_from_file_location("set_trade_mode", ROOT / "tools" / "set_trade_mode.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    code = tool.main(["--mode", "paper", "--before", "2026-03-02", "--log-dir", str(log)])
    assert code == 0
    assert {row["slug"]: row["mode"] for row in trade_store.list_trades(log)} == modes
    refused = tool.main(["--mode", "live", "--log-dir", str(log)])
    assert refused == 2
    unknown_id = next(row["id"] for row in trade_store.list_trades(log) if row["slug"] == "btc-updown-5m-12")
    applied = tool.main(["--mode", "paper", "--ids", str(unknown_id), "--log-dir", str(log), "--apply"])
    assert applied == 0
    assert next(row["mode"] for row in trade_store.list_trades(log) if row["id"] == unknown_id) == "paper"
    csv_modes = {
        row["slug"]: row["mode"]
        for row in csv.DictReader((log / "trades.csv").open(encoding="utf-8"))
    }
    assert csv_modes["btc-updown-5m-12"] == "paper"
    assert csv_modes["btc-updown-5m-11"] == "live"
    # A later migration does not undo the correction.
    trade_store.migrate_log_dir(log)
    assert next(row["mode"] for row in trade_store.list_trades(log) if row["id"] == unknown_id) == "paper"


def test_settlement_preserves_mode_and_live_is_not_written_as_paper(tmp_path):
    book = ExecutionBook(tmp_path / "execution_state.json")
    book.intents.append({
        "id": "abc",
        "slug": "btc-updown-5m-live",
        "start": 1,
        "end": 301,
        "side": "Up",
        "token_id": "tok",
        "stake_usd": 15,
        "limit_price": 0.5,
        "shares": 20,
        "cost_usd": 10,
        "fee_usd": 0.2,
        "created_ts": 10,
        "entry_time_la": "2026-06-01T12:00:00-04:00",
        "order_id": "oid-real",
        "status": "filled",
    })
    live = book.record_position_from_intent("abc")
    assert live["mode"] == "live"
    settled = book.settle_official(live, "Up", 101, "gamma_official", "2026-06-01T12:05:00-04:00")
    assert settled["mode"] == "live"
    assert book.flush_csv(tmp_path / "trades.csv") == 1
    stored = {row["slug"]: row["mode"] for row in trade_store.list_trades(tmp_path)}
    assert stored["btc-updown-5m-live"] == "live"

    bare = {
        "slug": "btc-updown-5m-blank", "side": "Down", "shares": 10, "cost_usd": 5, "fee_usd": 0,
        "entry_ts": 2, "entry_time_la": "2026-06-01T12:10:00-04:00",
    }
    book.positions.append(dict(bare))
    unknown = book.settle_official(book.positions[0], "Up", 90, "gamma_official", "2026-06-01T12:15:00-04:00")
    assert unknown["mode"] == "unknown"
    marked = dict(bare)
    marked["slug"] = "btc-updown-5m-oid"
    marked["entry_time_la"] = "2026-06-01T12:20:00-04:00"
    marked["entry_ts"] = 3
    marked["order_id"] = "oid-only"
    book.positions.append(marked)
    from_id = book.settle_official(book.positions[0], "Down", 90, "gamma_outcome_prices", "2026-06-01T12:25:00-04:00")
    assert from_id["mode"] == "live"
    forced = book.record_paper({"mode": "live", "slug": "btc-updown-5m-paper", "side": "Up", "shares": 1,
                                "cost_usd": 1, "fee_usd": 0, "entry_ts": 4,
                                "entry_time_la": "2026-06-01T12:30:00-04:00"})
    assert forced["mode"] == "paper"


def test_ladder_bankroll_uses_only_the_current_mode(tmp_path, caplog):
    path = tmp_path / "trades.csv"
    fields = ["entry_time_la", "result", "pnl_usd", "cost_usd", "settle_source", "mode"]
    rows = [
        {"entry_time_la": "2026-01-02T00:00:00-05:00", "result": "WIN", "pnl_usd": 10, "cost_usd": 15,
         "settle_source": "gamma_official", "mode": "paper"},
        {"entry_time_la": "2026-01-02T00:05:00-05:00", "result": "WIN", "pnl_usd": 40, "cost_usd": 15,
         "settle_source": "gamma_official", "mode": "live"},
        {"entry_time_la": "2026-01-02T00:10:00-05:00", "result": "WIN", "pnl_usd": 5, "cost_usd": 15,
         "settle_source": "gamma_official", "mode": "unknown"},
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    lad = ladder.Ladder(
        {"enabled": True, "start_bankroll": 2000, "start_time": "2026-01-01T00:00:00-05:00"},
        str(tmp_path),
    )
    with caplog.at_level(logging.INFO, logger="ladder"):
        paper = lad.refresh("paper")
    live = lad.refresh("live_blocked")
    both = lad.refresh(None)
    assert paper["bankroll"] == 2010
    assert paper["settled_since_start"] == 1
    assert paper["unknown_excluded"] == 1
    assert live["bankroll"] == 2040
    assert live["settled_since_start"] == 1
    assert both["bankroll"] == 2050
    assert both["settled_since_start"] == 2
    assert both["unknown_excluded"] == 1
    assert "unknown" in caplog.text


def _mode_row(entry, settle, result, pnl, mode, slug):
    values = {
        "entry_time_la": entry,
        "settle_time_la": settle,
        "slug": slug,
        "side": "Up",
        "ask_vwap": "0.55",
        "best_ask": "0.55",
        "fee_usd": "0.40",
        "fee_per_share": "0.02",
        "fair_prob": "0.62",
        "edge": "0.08",
        "shares": "30",
        "cost_usd": "15",
        "price_to_beat": "100",
        "final_price": "101",
        "result": result,
        "pnl_usd": pnl,
        "settle_source": "gamma_official",
        "secs_left_at_entry": "40",
        "sigma_ann": "0.5",
        "partial": "False",
        "mode": mode,
    }
    return ",".join(values[name] for name in settlement.CSV_FIELDS) + "\n"


def test_dashboard_api_filters_by_mode(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    header = ",".join(settlement.CSV_FIELDS) + "\n"
    (logs / "trades.csv").write_text(
        header
        + _mode_row("2026-12-09T10:00:00-05:00", "2026-12-09T10:05:00-05:00", "WIN", "4", "paper", "btc-updown-5m-p")
        + _mode_row("2026-12-09T11:00:00-05:00", "2026-12-09T11:05:00-05:00", "LOSS", "-3", "live", "btc-updown-5m-l")
        + _mode_row("2026-12-09T12:00:00-05:00", "2026-12-09T12:05:00-05:00", "WIN", "1", "unknown", "btc-updown-5m-u"),
        encoding="utf-8",
    )
    (logs / "state.json").write_text(json.dumps({
        "mode": "paper",
        "updated_la": "2026-12-09T12:00:00-05:00",
        "eval": {"slug": "btc-updown-5m-p", "sides": {}},
        "open_positions": [
            {"slug": "btc-updown-5m-p", "side": "Up", "mode": "paper", "shares": 10, "cost_usd": 4, "fee_usd": 0.1},
        ],
    }), encoding="utf-8")
    store = Store(tmp_path, sleep=lambda _seconds: None)
    meta = store.meta(now=NOW)
    assert meta["default_mode"] == "paper"
    assert meta["orders"] == "not sent"
    paper = store.analytics(Query(preset="all", mode="paper"), now=NOW)
    live = store.analytics(Query(preset="all", mode="live"), now=NOW)
    unknown = store.analytics(Query(preset="all", mode="unknown"), now=NOW)
    everything = store.analytics(Query(preset="all", mode="all"), now=NOW)
    compared = store.analytics(Query(preset="all", mode="compare"), now=NOW)
    assert paper["kpis"]["net"] == 4
    assert paper["kpis"]["trades"] == 1
    assert paper["mode_counts"]["unknown"] == 1
    assert live["kpis"]["net"] == -3
    assert unknown["kpis"]["trades"] == 1
    assert everything["kpis"]["net"] == 2
    assert everything["kpis"]["trades"] == 3
    assert compared["kpis"]["net"] == 1
    assert compared["kpis"]["trades"] == 2
    assert compared["comparison"]["paper"]["kpis"]["net"] == 4
    assert compared["comparison"]["live"]["kpis"]["net"] == -3
    assert "unknown" in {row["key"] for row in everything["breakdowns"]["mode"]}
    table = store.trades(Query(preset="all", mode="live"), now=NOW)
    assert table["total"] == 1
    assert table["trades"][0]["mode"] == "live"
    exported = store.export_csv(Query(preset="all", mode="paper"), now=NOW)
    assert exported.splitlines()[0].split(",").count("mode") == 1
    assert "btc-updown-5m-p" in exported
    assert "btc-updown-5m-l" not in exported
    with pytest.raises(ValueError):
        store.analytics(Query(preset="all", mode="nope"), now=NOW)

    server = dashboard.serve(store, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/analytics?preset=all&mode=paper", timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/trades.csv?preset=all&mode=live", timeout=5) as response:
            csv_body = response.read().decode("utf-8")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/analytics?preset=all&mode=nope", timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("a bad mode should be a 400")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert body["orders"] == "not sent"
    assert body["kpis"]["net"] == 4
    assert "mode" in csv_body.splitlines()[0]
    assert "btc-updown-5m-l" in csv_body
    assert "btc-updown-5m-p" not in csv_body


def test_view_pnl_and_risk_report_accept_mode(tmp_path):
    import pnl_chart
    import risk_report
    import view

    assert view.include_position({"mode": "paper"}, "paper") is True
    assert view.include_position({"mode": "live"}, "paper") is False
    assert view.include_position({}, "all") is True
    assert view.include_position({}, "paper") is False

    la = __import__("zoneinfo").ZoneInfo("America/Los_Angeles")
    text = (
        "entry_time_la,settle_time_la,slug,side,result,pnl_usd,cost_usd,fee_usd,settle_source,mode\n"
        "2026-11-10T10:00:00-08:00,2026-11-10T10:05:00-08:00,btc-a,Up,WIN,4,15,0.4,gamma_official,paper\n"
        "2026-11-10T11:00:00-08:00,2026-11-10T11:05:00-08:00,btc-b,Down,LOSS,-3,15,0.4,gamma_official,live\n"
    )
    trades = pnl_chart.parse_trades(text, la)
    assert [trade.mode for trade in trades] == ["paper", "live"]
    assert [trade.pnl for trade in pnl_chart.filter_trades(trades, la, mode="paper")] == [4]
    assert [trade.pnl for trade in pnl_chart.filter_trades(trades, la, mode="live")] == [-3]
    summary = pnl_chart.summarize(trades, "America/Los_Angeles", la, mode_filter="all")
    assert "mode all" in "\n".join(pnl_chart.header_lines(summary))

    csv_path = tmp_path / "trades.csv"
    csv_path.write_text(text, encoding="utf-8")
    rows, _unresolved = risk_report.load_trades("paper", path=str(csv_path))
    assert len(rows) == 1 and rows[0]["mode"] == "paper"
    live_rows, _ = risk_report.load_trades("live", path=str(csv_path))
    assert len(live_rows) == 1 and live_rows[0]["mode"] == "live"
