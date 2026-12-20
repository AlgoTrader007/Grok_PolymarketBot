"""Ask floor, ask cap, skip log, and the same gate for paper and live."""
import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import gates
import skip_report
import view


def test_code_and_config_defaults_keep_a_five_cent_edge():
    assert gates.trader_band({}) == {
        "min_price": 0.30,
        "max_price": 0.65,
        "edge_threshold": 0.05,
        "depth_cushion_mult": 1.5,
        "limit_price_extra_ticks": 1,
    }
    assert gates.DEFAULT_MIN_PRICE == 0.30
    assert gates.DEFAULT_MAX_PRICE == 0.65
    assert gates.DEFAULT_EDGE_THRESHOLD == 0.05
    assert gates.DEFAULT_DEPTH_CUSHION_MULT == 1.5
    assert gates.DEFAULT_LIMIT_PRICE_EXTRA_TICKS == 1
    root = Path(__file__).resolve().parents[1]
    text = (root / "config.toml").read_text(encoding="utf-8")
    import tomllib
    trader = tomllib.loads(text)["trader"]
    assert trader["min_price"] == 0.60
    assert trader["max_price"] == 0.635
    assert trader["edge_threshold"] == 0.065
    assert trader["depth_cushion_mult"] == 1.5
    assert trader["limit_price_extra_ticks"] == 1
    live = tomllib.loads(text)["live"]
    assert live["enabled"] is False
    assert live["order_type"] == "FOK"


def test_fill_settings_reject_a_cushion_below_one_and_a_fractional_tick_count():
    import bot
    bot.validate_trader_fill({})
    bot.validate_trader_fill({"depth_cushion_mult": 1, "limit_price_extra_ticks": 0})
    bot.validate_trader_fill({"depth_cushion_mult": 1.5, "limit_price_extra_ticks": 1.0})
    bot.validate_trader_fill(bot.TC)
    import pytest
    with pytest.raises(bot.ConfigError, match="depth_cushion_mult"):
        bot.validate_trader_fill({"depth_cushion_mult": 0.5})
    with pytest.raises(bot.ConfigError, match="depth_cushion_mult"):
        bot.validate_trader_fill({"depth_cushion_mult": "wide"})
    with pytest.raises(bot.ConfigError, match="limit_price_extra_ticks"):
        bot.validate_trader_fill({"limit_price_extra_ticks": -1})
    with pytest.raises(bot.ConfigError, match="limit_price_extra_ticks"):
        bot.validate_trader_fill({"limit_price_extra_ticks": 1.5})
    with pytest.raises(bot.ConfigError, match="limit_price_extra_ticks"):
        bot.validate_trader_fill({"limit_price_extra_ticks": True})


def test_check_prints_the_band_and_stays_in_paper():
    import bot
    assert bot.TC["min_price"] == 0.60
    assert bot.TC["max_price"] == 0.635
    assert bot.TC["edge_threshold"] == 0.065
    assert bot.CFG["live"]["enabled"] is False
    assert "price_floor" in bot.SIGNAL_SKIP_REASONS
    assert skip_report.RELATIVE_LOG.replace("\\", "/") == "events/skips.jsonl"
    code, text = bot.format_check(bot.CFG, {}, kill_exists=False, env_file_exists=False)
    assert code == 1
    assert "mode: paper" in text
    assert "orders: not sent" in text
    assert "feed.source: polybolt" in text
    assert "feed.creds: no" in text
    assert "min_price: 0.60" in text
    assert "max_price: 0.635" in text
    assert "edge_threshold: 0.065" in text
    assert "depth_cushion_mult: 1.50" in text
    assert "limit_price_extra_ticks: 1" in text
    assert "order_type: FOK" in text


def test_skip_report_counts_price_floor_and_price_cap(tmp_path, capsys):
    path = tmp_path / "skips.jsonl"
    rows = [
        {"ts_la": "2026-11-16T01:00:00-08:00", "type": "skip", "reason": "price_floor", "reasons": ["price_floor"], "ask": 0.22},
        {"ts_la": "2026-11-16T01:00:01-08:00", "type": "skip", "reason": "price_floor", "reasons": ["feed_stale", "price_floor"]},
        {"ts_la": "2026-11-16T01:00:02-08:00", "type": "skip", "reason": "price_cap", "reasons": ["price_cap"]},
        {"ts_la": "2026-11-10T01:00:00-08:00", "type": "skip", "reason": "price_floor", "reasons": ["price_floor"]},
        {"ts_la": "2026-11-16T01:00:03-08:00", "type": "skip", "reason": "edge"},
        {"ts_la": "2026-11-16T01:00:04-08:00", "type": "skip", "reason": "insufficient_balance", "reasons": ["insufficient_balance"]},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert skip_report.main(["--path", str(path), "--day", "2026-11-16"]) == 0
    out = capsys.readouterr().out
    assert "price_floor: 2" in out
    assert "price_cap: 1" in out
    assert "edge: 1" in out
    assert "feed_stale: 1" in out
    assert "insufficient_balance: 1" in out
    assert "orders: not sent" in out
    assert "2026-11-10" not in out

    assert skip_report.main(["--path", str(tmp_path / "missing.jsonl")]) == 0
    empty = capsys.readouterr().out
    assert "price_floor: 0" in empty
    assert "price_cap: 0" in empty
    assert "lines: 0" in empty
    assert "orders: not sent" in empty


def test_skip_record_names_price_floor():
    rec = skip_report.record(
        "btc-updown-5m-1", "Up",
        {"reasons": ["feed_stale", "price_floor"], "best_ask": 0.22, "edge": 0.4},
        0.30, 0.65,
    )
    assert rec["type"] == "skip"
    assert rec["reason"] == "price_floor"
    assert rec["reasons"] == ["feed_stale", "price_floor"]
    assert rec["ask"] == 0.22
    assert rec["min_price"] == 0.30
    assert rec["max_price"] == 0.65
    assert skip_report.reasons_of({"reason": "price_cap"}) == ["price_cap"]
    assert skip_report.reasons_of({"reasons": ["insufficient_balance"]}) == ["insufficient_balance"]


def test_view_shows_price_floor_skip_reason(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "mode": "paper",
        "live_reason": "live_disabled",
        "kill": False,
        "realized_pnl": 0,
        "n_trades": 0,
        "n_wins": 0,
        "updated_la": "2026-11-16T01:00:00.000-08:00",
        "pid": 1,
        "eval": {
            "slug": "btc-updown-5m-1",
            "secs_left": 40,
            "blocked": ["price_floor", "price_cap"],
            "sides": {
                "Up": {
                    "fair": 0.8, "bid": 0.2, "ask": 0.22, "ask_size": 100,
                    "fee_ps": 0.012, "edge": 0.5, "book_age": 1, "status": "price_floor",
                },
            },
        },
    }), encoding="utf-8")
    from rich.console import Console
    buf = StringIO()
    Console(file=buf, force_terminal=False, width=220, color_system=None).print(view.render(path))
    text = buf.getvalue()
    assert "price_floor" in text
    assert "price_cap" in text
    assert "status" in text


class _Book:
    def __init__(self):
        self.paper = []
        self.live = []
        self.positions = []
        self.realized = 0.0
        self.n_trades = 0
        self.n_wins = 0

    def entry_block(self, *_args, **_kwargs):
        return None

    def kill_latched(self, _env):
        return False

    def open_cost(self):
        return 0.0

    def reserved_cost(self):
        return 0.0

    def record_paper(self, pos):
        self.paper.append(pos)
        self.positions.append(pos)
        return pos

    def begin_intent(self, spec, _attempts):
        self.live.append(spec)
        return {"id": "intent-1"}


def test_paper_and_live_share_the_floor_and_the_cap(monkeypatch):
    import bot
    logs = []
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logs.append((name, rec)))
    monkeypatch.setattr(bot.time, "time", lambda: 1_699_999_830.0)
    # Configured band (min_price 0.60, edge 0.065) and the fixed size_usd stake.
    # The ladder is off, so this path does not compound.
    monkeypatch.setattr(bot, "LADDER", None)
    assert bot.TC["min_price"] == 0.60
    assert bot.TC["edge_threshold"] == 0.065
    assert bot.current_stake() == float(bot.TC["size_usd"])
    fair = {"p_up": 0.90}

    def fake_fair(_mk):
        return {
            "K": 100, "spot": 100, "spot_now": 100, "nowcast": False, "cb": None,
            "twap": 100, "data_ts": 1_699_999_830, "tau": 60,
            "p_up": fair["p_up"], "method": "gbm_twap",
        }

    monkeypatch.setattr(bot, "compute_fair", fake_fair)
    start = 1_699_999_800
    now = 1_699_999_830.0
    saved = {
        "book": bot.S.book, "markets": bot.S.markets, "books": bot.S.books,
        "spot": bot.S.spot, "spot_recv": bot.S.spot_recv, "sigma": bot.S.sigma,
        "last_eval": bot.S.last_eval, "limits": bot.S.limits, "mode": bot.S.mode,
        "engine": bot.S.engine, "pending_submits": list(bot.S.pending_submits),
        "skip_logged": dict(bot.S.skip_logged),
    }
    book = _Book()
    up, down = "up-token", "down-token"

    def arm(ask):
        stamp = now
        bot.S.books = {
            up: {"asks": {ask: 100.0}, "bids": {0.20: 10.0}, "t": stamp, "exch_ts": stamp,
                 "tick": "0.01", "min_order_size": 5},
            down: {"asks": {0.80: 100.0}, "bids": {}, "t": stamp, "exch_ts": stamp,
                   "tick": "0.01", "min_order_size": 5},
        }

    try:
        bot.S.book = book
        bot.S.markets = {start: {
            "slug": f"btc-updown-5m-{start}", "start": start, "end": start + 300,
            "up": up, "down": down, "fee_rate": 0.07, "fee_exp": 1,
            "ptb_fresh": True, "accepting": True, "version": "v1",
            "tick": "0.01", "min_order_size": 5,
        }}
        bot.S.spot = {sec: 100.0 for sec in range(start, int(now) + 1)}
        bot.S.spot_recv = {1_699_999_830: now}
        bot.S.sigma = 1e-4
        bot.S.last_eval = {}
        bot.S.skip_logged = {}
        bot.S.limits = {"requested": False, "max_attempts": 2, "max_open_cost_usd": 75, "kill_env": False}
        bot.S.mode = "paper"
        bot.S.engine = None
        bot.S.pending_submits = []
        arm(0.22)
        bot.trader_eval(force=True)
        assert book.paper == []
        assert book.live == []
        floor_logs = [rec for name, rec in logs if name == skip_report.RELATIVE_LOG and rec.get("reason") == "price_floor"]
        cap_logs = [rec for name, rec in logs if name == skip_report.RELATIVE_LOG and rec.get("reason") == "price_cap"]
        assert len(floor_logs) == 1
        assert floor_logs[0]["ask"] == 0.22
        assert floor_logs[0]["reasons"] == ["price_floor"]
        assert floor_logs[0]["min_price"] == 0.60
        assert floor_logs[0]["max_price"] == 0.635
        assert len(cap_logs) == 1
        assert cap_logs[0]["ask"] == 0.80
        bot.trader_eval(force=True)
        assert len([rec for name, rec in logs if name == skip_report.RELATIVE_LOG and rec.get("reason") == "price_floor"]) == 1

        fair["p_up"] = 0.80
        arm(0.62)
        bot.trader_eval(force=True)
        assert len(book.paper) == 1
        assert book.paper[0]["best_ask"] == 0.62
        assert book.paper[0]["stake_usd"] == float(bot.TC["size_usd"])
        assert abs(book.paper[0]["cost_usd"] - float(bot.TC["size_usd"])) < 0.02
        assert book.live == []

        book.paper.clear()
        fair["p_up"] = 0.90
        arm(0.22)
        bot.S.limits = {"requested": True, "max_attempts": 2, "max_open_cost_usd": 75, "kill_env": False}
        bot.S.engine = SimpleNamespace(entry_allowed=True)
        bot.S.skip_logged = {}
        bot.S.last_eval = {}
        before = len(logs)
        bot.trader_eval(force=True)
        assert book.paper == []
        assert book.live == []
        assert any(
            name == skip_report.RELATIVE_LOG and rec.get("reason") == "price_floor"
            for name, rec in logs[before:]
        )

        # 0.63 is on the 0.01 tick and inside the configured 0.635 cap.
        # The next tick, 0.64, is above that cap, so the live limit stays 0.63.
        arm(0.63)
        bot.trader_eval(force=True)
        assert book.paper == []
        assert len(book.live) == 1
        assert book.live[0]["limit_price"] == 0.63
        assert book.live[0]["planned_limit_price"] == 0.63
        assert book.live[0]["planned_best_ask"] == 0.63
        assert book.live[0]["order_type"] == "FOK"
        assert book.live[0]["depth_cushion_mult"] == 1.5
        assert abs(book.live[0]["planned_cost_usd"] - book.live[0]["stake_usd"]) < 0.02
        assert book.live[0]["side"] == "Up"
        assert book.live[0]["stake_usd"] == float(bot.TC["size_usd"])
    finally:
        bot.S.book = saved["book"]
        bot.S.markets = saved["markets"]
        bot.S.books = saved["books"]
        bot.S.spot = saved["spot"]
        bot.S.spot_recv = saved["spot_recv"]
        bot.S.sigma = saved["sigma"]
        bot.S.last_eval = saved["last_eval"]
        bot.S.limits = saved["limits"]
        bot.S.mode = saved["mode"]
        bot.S.engine = saved["engine"]
        bot.S.pending_submits = saved["pending_submits"]
        bot.S.skip_logged = saved["skip_logged"]
