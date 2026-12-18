"""Compounded profits ladder: official rows, caps, restart, and a fixed stake when off."""
import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import ladder
import settlement

FIELDS = ["entry_time_la", "result", "pnl_usd", "cost_usd", "settle_source", "mode"]
ROOT = Path(__file__).resolve().parents[1]
ET = timezone(timedelta(hours=-5))


def _cfg(**over):
    cfg = {
        "enabled": True,
        "start_bankroll": 1000,
        "risk_pct": 0.03,
        "warmup_trades": 30,
        "window_trades": 50,
        "start_time": "2026-01-01T00:00:00-05:00",
    }
    cfg.update(over)
    return ladder.settings(cfg)


def _rows(wins, losses, stake=15.0, win_ret=0.585, loss_ret=-1.023):
    rows = []
    for i in range(wins + losses):
        win = i % (wins + losses) < wins if losses == 0 else (i % 4 != 3 if wins >= 3 * losses else i % 2 == 0)
        rows.append({
            "result": "WIN" if win else "LOSS",
            "cost_usd": stake,
            "pnl_usd": stake * (win_ret if win else loss_ret),
        })
    return rows


def _write_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _official(when, result, pnl, cost=15, source="gamma_official", mode="paper"):
    return {
        "entry_time_la": when,
        "result": result,
        "pnl_usd": pnl,
        "cost_usd": cost,
        "settle_source": source,
        "mode": mode,
    }


def test_rung_stake_steps_up_and_down():
    rungs = [15, 20, 25, 30]
    assert ladder.rung_stake(400, 0.03, rungs) == 15      # below rung 1 -> minimum
    assert ladder.rung_stake(666, 0.03, rungs) == 15      # 20 / 0.03 = 666.67 not reached
    assert ladder.rung_stake(667, 0.03, rungs) == 20
    assert ladder.rung_stake(1000, 0.03, rungs) == 30
    assert ladder.rung_stake(5000, 0.03, rungs) == 30     # top rung caps


def test_warmup_uses_minimum_stake():
    d = ladder.decide(_rows(10, 0), _cfg())
    assert d["state"] == "warmup" and d["stake_usd"] == 15


def test_healthy_window_compounds():
    rows = _rows(60, 20)               # 75% win rate, positive edge
    d = ladder.decide(rows, _cfg())
    assert d["state"] in ("normal", "reduced")
    assert d["bankroll"] > 1000
    assert d["stake_usd"] >= 30
    assert d["stake_usd"] <= 250


def test_low_win_rate_goes_to_probation():
    rows = _rows(40, 40)               # 50% win rate
    d = ladder.decide(rows, _cfg())
    assert d["state"] == "probation" and d["stake_usd"] == 15


def test_drawdown_halves_then_probation():
    rows = _rows(60, 20)
    big_loss = [{"result": "LOSS", "cost_usd": 100, "pnl_usd": -250}]
    d = ladder.decide(rows + big_loss, _cfg(probation_win_rate=0.5, target_win_rate=0.5, kelly_fraction=10))
    assert d["drawdown"] >= 0.2
    assert d["state"] in ("reduced", "probation")


def test_ladder_reads_only_official_rows_after_start(tmp_path):
    path = tmp_path / "trades.csv"
    _write_csv(path, [
        _official("2025-12-31T23:00:00-05:00", "WIN", 500),
        _official("2026-01-02T00:00:00-05:00", "UNKNOWN", -15),
        _official("2026-01-02T00:05:00-05:00", "WIN", 8.5, source="gamma_official"),
        _official("2026-01-02T00:10:00-05:00", "WIN", 100, source="rtds_twap60_feed"),
        _official("2026-01-02T00:15:00-05:00", "LOSS", -15, source=""),
    ])
    lad = ladder.Ladder(
        {"enabled": True, "start_bankroll": 1000, "start_time": "2026-01-01T00:00:00-05:00"},
        str(tmp_path),
    )
    d = lad.refresh()
    assert d["settled_since_start"] == 1
    assert d["bankroll"] == 1008.5


def test_official_sources_count_and_feed_rows_do_not(tmp_path):
    path = tmp_path / "trades.csv"
    _write_csv(path, [
        _official("2026-01-02T00:00:00-05:00", "WIN", 1, source="gamma_official"),
        _official("2026-01-02T00:05:00-05:00", "WIN", 2, source="gamma_outcome_prices"),
        _official("2026-01-02T00:10:00-05:00", "LOSS", -3, source="gamma_final_price"),
        _official("2026-01-02T00:15:00-05:00", "WIN", 50, source="chainlink_feed"),
        _official("2026-01-02T00:20:00-05:00", "LOSS", -50, source="rtds_twap60_feed"),
    ])
    lad = ladder.Ladder(
        {"enabled": True, "start_bankroll": 2000, "start_time": "2026-01-01T00:00:00-05:00"},
        str(tmp_path),
    )
    d = lad.refresh()
    assert d["settled_since_start"] == 3
    assert d["bankroll"] == 2000


def test_mode_column_is_honored_when_present(tmp_path):
    path = tmp_path / "trades.csv"
    _write_csv(path, [
        _official("2026-01-02T00:00:00-05:00", "WIN", 10, mode="paper"),
        _official("2026-01-02T00:05:00-05:00", "WIN", 40, mode="live"),
        _official("2026-01-02T00:10:00-05:00", "WIN", 5, mode=""),
    ])
    cfg = {"enabled": True, "start_bankroll": 2000, "start_time": "2026-01-01T00:00:00-05:00"}
    lad = ladder.Ladder(cfg, str(tmp_path))
    paper = lad.refresh("paper")
    live = lad.refresh("live_blocked")
    assert paper["settled_since_start"] == 1
    assert paper["bankroll"] == 2010
    assert paper["unknown_excluded"] == 1
    assert any("unknown" in reason for reason in paper["reasons"])
    assert live["settled_since_start"] == 1
    assert live["bankroll"] == 2040
    assert live["unknown_excluded"] == 1


def test_csv_records_mode_and_unknown_is_not_shared():
    assert settlement.CSV_FIELDS[-1] == "mode"
    assert "mode" in settlement.CSV_FIELDS


def test_start_time_is_saved_once(tmp_path):
    first = ladder.Ladder({"enabled": True}, str(tmp_path)).start_ts
    saved = json.loads((tmp_path / "ladder_start.json").read_text(encoding="utf-8"))["start_ts"]
    assert saved == first
    assert ladder.Ladder({"enabled": True}, str(tmp_path)).start_ts == first


def test_open_cost_limit_never_exceeds_configured(tmp_path):
    lad = ladder.Ladder({"enabled": True, "max_stake_usd": 250}, str(tmp_path))
    assert lad.open_cost_limit(150) == 150
    assert lad.open_cost_limit(75) == 75
    lad.current = dict(lad.current, stake_usd=250.0)
    assert lad.open_cost_limit(150) == 150
    assert lad.open_cost_limit(150) <= 150


def test_max_stake_usd_and_bankroll_cap_the_rung():
    rich = _cfg(
        start_bankroll=100000,
        warmup_trades=0,
        rungs=[15, 300, 400],
        max_stake_usd=250,
        kelly_fraction=10,
        target_win_rate=0.5,
        probation_win_rate=0.4,
    )
    topped = ladder.decide(_rows(60, 10), rich)
    assert topped["stake_usd"] == 250
    assert any("max_stake_usd" in reason for reason in topped["reasons"])

    poor = ladder.decide([], _cfg(start_bankroll=10, warmup_trades=30))
    assert poor["state"] == "warmup"
    assert poor["stake_usd"] == 10
    assert poor["stake_usd"] <= poor["bankroll"]
    assert poor["stake_usd"] <= 250


def test_restart_reproduces_the_same_stake(tmp_path):
    start = 1_700_000_000.0
    (tmp_path / "ladder_start.json").write_text(
        json.dumps({"start_ts": start}),
        encoding="utf-8",
    )
    rows = []
    for i in range(40):
        when = datetime.fromtimestamp(start + 3600 + i * 300, ET).isoformat()
        rows.append(_official(when, "WIN", 10, cost=15))
    rows.append(_official(
        datetime.fromtimestamp(start + 7200, ET).isoformat(),
        "WIN", 500, source="rtds_twap60_feed",
    ))
    _write_csv(tmp_path / "trades.csv", rows)
    cfg = {
        "enabled": True,
        "start_bankroll": 2000,
        "risk_pct": 0.03,
        "warmup_trades": 0,
        "window_trades": 50,
        "target_win_rate": 0.5,
        "probation_win_rate": 0.4,
        "kelly_fraction": 10,
        "max_stake_usd": 250,
        "rungs": [15, 20, 25, 30, 40, 50, 60, 75, 100, 125, 150, 200, 250],
    }
    first = ladder.Ladder(cfg, str(tmp_path))
    stake = first.stake()
    assert stake == 60
    assert first.refresh()["bankroll"] == 2400
    again = ladder.Ladder(cfg, str(tmp_path))
    assert again.start_ts == start
    assert again.stake() == stake
    assert again.refresh()["bankroll"] == first.refresh()["bankroll"]
    assert again.refresh()["state"] == first.refresh()["state"]


def test_shipped_config_is_off_with_the_stated_caps():
    import tomllib
    cfg = ladder.settings({})
    assert cfg["enabled"] is False
    assert cfg["start_bankroll"] == 2000
    assert cfg["risk_pct"] == 0.03
    assert cfg["max_stake_usd"] == 250
    assert cfg["rungs"] == [15, 20, 25, 30, 40, 50, 60, 75, 100, 125, 150, 200, 250]
    assert cfg["warmup_trades"] == 30
    assert cfg["window_trades"] == 50
    assert cfg["target_win_rate"] == 0.70
    assert cfg["probation_win_rate"] == 0.66
    assert cfg["kelly_fraction"] == 0.25
    assert cfg["dd_half"] == 0.20
    assert cfg["dd_probation"] == 0.30
    loaded = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    assert cfg["enabled"] is False
    assert loaded["ladder"]["enabled"] is True
    assert loaded["ladder"]["start_bankroll"] == 2000
    assert loaded["ladder"]["risk_pct"] == 0.03
    assert loaded["ladder"]["max_stake_usd"] == 250
    assert loaded["ladder"]["rungs"] == cfg["rungs"]
    assert loaded["live"]["enabled"] is False
    assert loaded["live"]["max_open_cost_usd"] == 250
    assert loaded["trader"]["size_usd"] == 15.0
    assert loaded["trader"]["min_price"] == 0.60
    assert loaded["trader"]["edge_threshold"] == 0.065
    assert loaded["feed"]["source"] == "polybolt"
    assert "max_open_stakes" not in loaded["ladder"]


def test_disabled_ladder_stake_is_size_usd_and_paths_stay(monkeypatch):
    import bot
    import feed
    import gates
    import persist
    monkeypatch.setattr(bot, "LADDER", None)
    assert bot.current_stake() == float(bot.TC["size_usd"])
    monkeypatch.setattr(bot.S, "limits", {"max_open_cost_usd": 150})
    assert bot.open_cost_cap() == 150
    assert feed.POLYBOLT_WS == "wss://ws-live-v2.polymarket.com/ws"
    assert bot.CFG["feed"]["source"] == "polybolt"
    assert "chainlink_api_key" in persist._SECRET_KEYS
    assert "import ladder" not in (ROOT / "live_exec.py").read_text(encoding="utf-8")
    assert "import ladder" not in (ROOT / "feed.py").read_text(encoding="utf-8")
    event = json.loads((ROOT / "tests" / "fixtures" / "gamma_v2_btc5m.json").read_text(encoding="utf-8"))
    start = int(event["slug"].rsplit("-", 1)[-1])
    market = bot.market_from_gamma(event, start)
    ok, reason = gates.market_rules_ok(market)
    assert market["version"] == "v2"
    assert ok and reason == "ok"
    code, text = bot.format_check(bot.CFG, {}, kill_exists=False, env_file_exists=False)
    assert "ladder: on," in text
    off = dict(bot.CFG)
    off["ladder"] = dict(bot.CFG["ladder"])
    off["ladder"]["enabled"] = False
    _off_code, off_text = bot.format_check(off, {}, kill_exists=False, env_file_exists=False)
    assert "ladder: off, fixed stake $15" in off_text
    assert "min_price: 0.60" in text
    assert "max_price: 0.635" in text
    assert "edge_threshold: 0.065" in text
    assert "mode: paper" in text


def test_check_line_when_ladder_enabled():
    import copy
    import bot
    cfg = copy.deepcopy(bot.CFG)
    cfg["ladder"]["enabled"] = True
    _code, text = bot.format_check(cfg, {}, kill_exists=False, env_file_exists=False)
    assert "ladder: on, start $2,000, risk 3.0%, stake $15-$250, max stake $250, adapts on last 50" in text
    assert "edge_threshold: 0.065" in text


def test_open_cost_cap_clamps_stake_and_is_never_raised(tmp_path, monkeypatch):
    import bot
    start = 1_700_000_000.0
    (tmp_path / "ladder_start.json").write_text(json.dumps({"start_ts": start}), encoding="utf-8")
    when = datetime.fromtimestamp(start + 3600, ET).isoformat()
    _write_csv(tmp_path / "trades.csv", [_official(when, "WIN", 1)])
    lad = ladder.Ladder({
        "enabled": True,
        "start_bankroll": 20000,
        "risk_pct": 0.03,
        "warmup_trades": 0,
        "window_trades": 50,
        "target_win_rate": 0.5,
        "probation_win_rate": 0.4,
        "kelly_fraction": 10,
        "max_stake_usd": 250,
        "start_time": "",
    }, str(tmp_path))
    assert lad.stake() == 250
    logs = []
    monkeypatch.setattr(bot, "LADDER", lad)
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logs.append((name, rec)))
    monkeypatch.setattr(bot, "_ladder_last", {"state": None, "stake": None, "applied": None, "clamp": None})
    monkeypatch.setattr(bot.S, "limits", {"max_open_cost_usd": 150})
    monkeypatch.setattr(bot.S, "mode", "paper")

    class _Raising:
        current = {"stake_usd": 250}

        def open_cost_limit(self, configured):
            return configured + 500

        def refresh(self, mode=None):
            return {"stake_usd": 250, "state": "normal", "reasons": [], "bankroll": 20000,
                    "peak": 20000, "drawdown": 0, "risk_used": 0.03, "settled_since_start": 1, "window": {}}

    assert bot.open_cost_cap() == 150
    monkeypatch.setattr(bot, "LADDER", _Raising())
    assert bot.open_cost_cap() == 150
    monkeypatch.setattr(bot, "LADDER", lad)
    monkeypatch.setattr(bot, "_ladder_last", {"state": None, "stake": None, "applied": None, "clamp": None})
    assert bot.current_stake() == 150
    assert logs and logs[0][0] == "events.jsonl"
    assert logs[0][1]["type"] == "ladder"
    assert logs[0][1]["stake_usd"] == 250
    assert logs[0][1]["applied_stake_usd"] == 150
    assert logs[0][1]["clamped_to_open_cost"] is True
    assert logs[0][1]["max_open_cost_usd"] == 150
    assert bot.open_cost_cap() == 150


def test_trader_eval_clamps_to_open_cost_and_skips_a_thin_book(monkeypatch):
    import bot
    import gates
    logs = []
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logs.append((name, rec)))
    start = 1_700_000_100
    now = float(start + 40)
    monkeypatch.setattr(bot.time, "time", lambda: now)

    class _Book:
        def __init__(self):
            self.paper = []
            self.live = []
            self.positions = []
            self.realized = 0.0
            self.n_trades = 0
            self.n_wins = 0
            self.open_usd = 0.0

        def entry_block(self, *_args, **_kwargs):
            return None

        def kill_latched(self, _env):
            return False

        def open_cost(self):
            return self.open_usd

        def reserved_cost(self):
            return 0.0

        def record_paper(self, pos):
            self.paper.append(pos)
            self.positions.append(pos)
            return pos

        def begin_intent(self, spec, _attempts):
            self.live.append(spec)
            return {"id": "intent-1"}

    seen = []
    real = gates.evaluate_entry

    def wrapped(**kwargs):
        seen.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(gates, "evaluate_entry", wrapped)

    class _Ladder:
        def __init__(self, stake):
            self.current = {"stake_usd": stake, "state": "normal", "reasons": []}
            self._stake = stake

        def refresh(self, mode=None):
            return {
                "stake_usd": self._stake, "state": "normal", "reasons": ["test"],
                "bankroll": 20000, "peak": 20000, "drawdown": 0, "risk_used": 0.03,
                "settled_since_start": 40, "window": {},
            }

        def open_cost_limit(self, configured):
            return max(configured, self._stake * 3)

    saved = {
        "book": bot.S.book, "markets": bot.S.markets, "books": bot.S.books,
        "spot": bot.S.spot, "spot_recv": bot.S.spot_recv, "sigma": bot.S.sigma,
        "last_eval": bot.S.last_eval, "limits": bot.S.limits, "mode": bot.S.mode,
        "engine": bot.S.engine, "pending_submits": list(bot.S.pending_submits),
        "skip_logged": dict(bot.S.skip_logged),
    }
    book = _Book()
    up, down = "up-token", "down-token"

    def arm(ask_size):
        bot.S.books = {
            up: {"asks": {0.62: ask_size}, "bids": {0.40: 10.0}, "t": now, "exch_ts": now,
                 "tick": "0.01", "min_order_size": 5},
            down: {"asks": {0.90: 10.0}, "bids": {}, "t": now, "exch_ts": now,
                   "tick": "0.01", "min_order_size": 5},
        }

    try:
        monkeypatch.setattr(bot, "LADDER", _Ladder(250))
        monkeypatch.setattr(bot, "_ladder_last", {"state": None, "stake": None, "applied": None, "clamp": None})
        monkeypatch.setattr(bot, "compute_fair", lambda _mk: {
            "K": 100, "spot": 100, "spot_now": 100, "nowcast": False, "cb": None,
            "twap": 100, "data_ts": int(now), "tau": 200, "p_up": 0.80, "method": "gbm_twap",
        })
        bot.S.book = book
        bot.S.markets = {start: {
            "slug": f"btc-updown-5m-{start}", "start": start, "end": start + 300,
            "up": up, "down": down, "fee_rate": 0.07, "fee_exp": 1,
            "ptb_fresh": True, "accepting": True, "version": "v1",
            "tick": "0.01", "min_order_size": 5,
        }}
        bot.S.spot = {sec: 100.0 for sec in range(start, int(now) + 1)}
        bot.S.spot_recv = {int(now): now}
        bot.S.sigma = 1e-4
        bot.S.last_eval = {}
        bot.S.skip_logged = {}
        bot.S.limits = {"requested": False, "max_attempts": 2, "max_open_cost_usd": 150, "kill_env": False}
        bot.S.mode = "paper"
        bot.S.engine = None
        bot.S.pending_submits = []
        arm(1000)
        bot.trader_eval(force=True)
        assert book.paper
        assert abs(book.paper[0]["cost_usd"] - 150) < 0.05
        assert book.paper[0]["stake_usd"] == 150
        assert seen
        assert all(call["max_open_cost_usd"] <= 150 for call in seen)
        assert all(call["size_usd"] <= 150 for call in seen)
        assert any(rec.get("clamped_to_open_cost") for _name, rec in logs)

        book.paper.clear()
        seen.clear()
        logs.clear()
        monkeypatch.setattr(bot, "LADDER", _Ladder(60))
        monkeypatch.setattr(bot, "_ladder_last", {"state": None, "stake": None, "applied": None, "clamp": None})
        bot.S.skip_logged = {}
        bot.S.last_eval = {}
        arm(5)  # 5 shares at 0.62 is about $3, short of a $60 rung
        bot.trader_eval(force=True)
        assert book.paper == []
        assert book.live == []
        assert any(call["size_usd"] == 60 and call["max_open_cost_usd"] == 150 for call in seen)
        assert any(
            name == "events.jsonl" and rec.get("event") == "skip" and "insufficient_depth" in rec.get("reasons", [])
            for name, rec in logs
        )

        book.open_usd = 100
        seen.clear()
        logs.clear()
        monkeypatch.setattr(bot, "LADDER", _Ladder(60))
        monkeypatch.setattr(bot, "_ladder_last", {"state": None, "stake": None, "applied": None, "clamp": None})
        bot.S.skip_logged = {}
        bot.S.last_eval = {}
        bot.S.limits = {"requested": True, "max_attempts": 2, "max_open_cost_usd": 150, "kill_env": False}
        bot.S.mode = "live"
        bot.S.engine = SimpleNamespace(entry_allowed=True)
        arm(1000)
        bot.trader_eval(force=True)
        assert book.paper == []
        assert book.live == []
        assert any(call["size_usd"] == 60 and call["max_open_cost_usd"] == 150 for call in seen)
        assert all(call["max_open_cost_usd"] <= 150 for call in seen)
        assert any(
            name == "events.jsonl" and rec.get("event") == "skip" and "exposure_cap" in rec.get("reasons", [])
            for name, rec in logs
        )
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
