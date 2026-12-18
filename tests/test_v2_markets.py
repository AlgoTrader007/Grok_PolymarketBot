"""Protocol V2 BTC 5-minute markets: rules, fees, settlement, and skip reasons.

Fixtures are trimmed public Gamma and CLOB payloads fetched 2026-12-04.
No order is sent.
"""
import json
from decimal import Decimal
from pathlib import Path

import gates
import settlement
import skip_report

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _window(event):
    import bot
    start = int(event["slug"].rsplit("-", 1)[-1])
    return bot.market_from_gamma(event, start)


def test_v1_and_matching_v2_pass_and_unknown_versions_do_not():
    v1 = _window(_load("gamma_v1_btc5m.json"))
    v2 = _window(_load("gamma_v2_btc5m.json"))
    live = _window(_load("gamma_v2_btc5m_live.json"))
    assert v1["version"] == "v1"
    assert v1["fee_rate"] == 0.05 and v1["fee_exp"] == 1.0
    assert v2["version"] == "v2" and live["version"] == "v2"
    assert v2["fee_rate"] == 0.05 and live["fee_rate"] == 0.05
    assert v1["up"] != v2["up"]
    for market in (v1, v2, live):
        ok, reason = gates.market_rules_ok(market)
        assert ok, (market["slug"], reason)
    refused, why = gates.market_rules_ok({**v2, "version": "v3"})
    assert not refused and why == "version"
    also, why = gates.market_rules_ok({**v2, "version": "v2.1"})
    assert not also and why == "version"
    upper, why = gates.market_rules_ok({**live, "version": "V2"})
    assert upper, why


def test_v2_is_refused_when_the_btc_5m_twap60_shape_breaks():
    v2 = _window(_load("gamma_v2_btc5m.json"))
    cases = {
        "resolution_source": {**v2, "resolution_source": "https://example.test/spot"},
        "twap_lookback": {**v2, "crypto_config": {**v2["crypto_config"], "twapLookbackSeconds": 30}},
        "twap_disabled": {**v2, "crypto_config": {**v2["crypto_config"], "twapEnabled": False}},
        "crypto_config": {**v2, "crypto_config": {**v2["crypto_config"], "asset": "eth"}},
        "duration": {**v2, "end": v2["start"] + 900},
        "tokens": {**v2, "up": None},
        "slug": {**v2, "slug": "eth-updown-5m-" + str(v2["start"])},
    }
    for expected, market in cases.items():
        ok, reason = gates.market_rules_ok(market)
        assert not ok and reason == expected, (expected, reason)
    # v2 must name the 60-second Chainlink stream, not only the word twap.
    bare = {**v2, "resolution_source": "https://data.chain.link/streams/btc-usd-twap-streams"}
    assert gates.market_rules_ok(bare)[1] == "resolution_source"
    garbled = {**v2, "crypto_config": {**v2["crypto_config"], "twapLookbackSeconds": "nope"}}
    assert gates.market_rules_ok(garbled)[1] == "twap_lookback"


def test_v2_trading_ids_are_position_ids():
    import bot
    event = _load("gamma_v2_btc5m.json")
    market = event["markets"][0]
    assert market["positionIds"] == json.loads(market["clobTokenIds"])
    up, down = bot.outcome_token_ids(market, "v2")
    assert up == market["positionIds"][0]
    assert down == market["positionIds"][1]
    split = json.loads(json.dumps(market))
    split["positionIds"] = ["11", "22"]
    assert bot.outcome_token_ids(split, "v2") == ("11", "22")
    missing = json.loads(json.dumps(market))
    missing.pop("positionIds")
    assert bot.outcome_token_ids(missing, "v2") == (None, None)
    v1 = _load("gamma_v1_btc5m.json")["markets"][0]
    assert "positionIds" not in v1
    assert bot.outcome_token_ids(v1, "v1")[0] == json.loads(v1["clobTokenIds"])[0]


def test_v2_fee_matches_the_published_schedule_and_not_base_fee_1000():
    """docs.polymarket.com/trading/fees: fee = C * 0.05 * p * (1-p), 5 decimals.

    The fee table prints cents, so 0.65 is shown as $1.14. The 5-decimal charge
    is 1.13750. CLOB fd.r is 0.05. base_fee / tbf / mbf are 1000 and are not the rate.
    """
    clob = _load("clob_btc5m_v1_v2.json")
    expected = {
        Decimal("0.50"): Decimal("1.25000"),
        Decimal("0.60"): Decimal("1.20000"),
        Decimal("0.65"): Decimal("1.13750"),
        Decimal("0.30"): Decimal("1.05000"),
        Decimal("0.70"): Decimal("1.05000"),
    }
    for price, fee in expected.items():
        assert gates.fee_usd(Decimal("100"), price, Decimal("0.05"), Decimal(1)) == fee
    per = gates.fee_per_share(Decimal("0.60"), Decimal("0.05"), Decimal(1))
    assert per == Decimal("0.012")
    import model
    assert abs(model.fee_per_share(0.60, 0.05, 1) - 0.012) < 1e-12
    for name in ("v1_resolved", "v2_resolved", "v2_live"):
        info = clob[name]
        assert info["tbf"] == 1000 and info["mbf"] == 1000
        assert info["fee_rate"]["base_fee"] == 1000
        assert gates.fee_rates_conflict(0.05, 1, info["fd"]) is False
    assert gates.fee_rates_conflict(0.05, 1, {"r": 0.07, "e": 1}) is True
    assert gates.fee_rates_conflict(0.05, 1, {"r": 1000, "e": 1}) is True
    assert gates.fee_rates_conflict(0.05, 1, {"r": 0.05, "e": 2}) is True
    assert gates.fee_rates_conflict(0.05, 1, {}) is False


def test_resolved_v2_settles_from_gamma_like_v1():
    v1 = _window(_load("gamma_v1_btc5m.json"))
    up = _window(_load("gamma_v2_btc5m.json"))
    down = _window(_load("gamma_v2_btc5m_resolved_down.json"))
    live = _window(_load("gamma_v2_btc5m_live.json"))
    assert settlement.official_outcome(v1["closed"], v1["outcomePrices"], v1["meta"]) == ("Down", "gamma_official")
    assert settlement.official_outcome(up["closed"], up["outcomePrices"], up["meta"]) == ("Up", "gamma_official")
    assert settlement.official_outcome(down["closed"], down["outcomePrices"], down["meta"]) == ("Down", "gamma_official")
    assert settlement.official_outcome(live["closed"], live["outcomePrices"], live["meta"])[0] is None
    # The two official signals agree on the resolved v2 windows. A disagreement stays open.
    conflict = dict(up["meta"])
    conflict["finalPrice"] = conflict["priceToBeat"] - 1
    assert settlement.official_outcome(True, up["outcomePrices"], conflict)[0] is None


def test_skip_report_counts_market_rules_version(tmp_path, capsys):
    path = tmp_path / "skips.jsonl"
    row = skip_report.record(
        "btc-updown-5m-1796151600", "Up",
        {"reasons": ["market_rules:version"], "best_ask": 0.62, "edge": 0.1},
        0.60, 0.65,
    )
    assert row["reason"] == "market_rules:version"
    row["ts_la"] = "2026-12-04T01:00:00-05:00"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert skip_report.main(["--path", str(path)]) == 0
    out = capsys.readouterr().out
    assert "market_rules:version: 1" in out
    assert "orders: not sent" in out


class _Book:
    def __init__(self):
        self.paper = []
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
        raise AssertionError("live intent")


def test_paper_trades_a_matching_v2_window_and_logs_version_skips(monkeypatch):
    import bot
    event = _load("gamma_v2_btc5m_live.json")
    start = int(event["slug"].rsplit("-", 1)[-1])
    now = float(start + 40)
    market = bot.market_from_gamma(event, start)
    market["ptb_fresh"] = True
    market["fee_conflict"] = False
    logs = []
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logs.append((name, rec)))
    monkeypatch.setattr(bot.time, "time", lambda: now)

    def fake_fair(_mk):
        return {
            "K": 100, "spot": 100, "spot_now": 100, "nowcast": False, "cb": None,
            "twap": 100, "data_ts": int(now), "tau": 260, "p_up": 0.80, "method": "gbm_twap",
        }

    monkeypatch.setattr(bot, "compute_fair", fake_fair)
    saved = {name: getattr(bot.S, name) for name in (
        "book", "markets", "books", "spot", "spot_recv", "sigma", "last_eval",
        "limits", "mode", "engine", "pending_submits", "skip_logged",
    )}
    book = _Book()
    up, down = market["up"], market["down"]
    try:
        bot.S.book = book
        bot.S.markets = {start: market}
        bot.S.books = {
            up: {"asks": {0.62: 100.0}, "bids": {0.40: 10.0}, "t": now, "exch_ts": now,
                 "tick": "0.01", "min_order_size": 5},
            down: {"asks": {0.80: 100.0}, "bids": {}, "t": now, "exch_ts": now,
                   "tick": "0.01", "min_order_size": 5},
        }
        bot.S.spot = {sec: 100.0 for sec in range(start, int(now) + 1)}
        bot.S.spot_recv = {int(now): now}
        bot.S.sigma = 1e-4
        bot.S.last_eval = {}
        bot.S.skip_logged = {}
        bot.S.limits = {"requested": False, "max_attempts": 2, "max_open_cost_usd": 75, "kill_env": False}
        bot.S.mode = "paper"
        bot.S.engine = None
        bot.S.pending_submits = []
        bot.trader_eval(force=True)
        assert len(book.paper) == 1
        assert book.paper[0]["side"] == "Up"
        assert book.paper[0]["best_ask"] == 0.62
        assert abs(book.paper[0]["fee_per_share"] - 0.01178) < 0.00005
        assert bot.S.pending_submits == []
        assert not any(str(reason).startswith("market_rules") for _name, rec in logs for reason in rec.get("reasons") or [])

        book.paper.clear()
        market["version"] = "v3"
        bot.S.skip_logged = {}
        bot.S.last_eval = {}
        logs.clear()
        bot.trader_eval(force=True)
        assert book.paper == []
        version_logs = [
            rec for name, rec in logs
            if name == skip_report.RELATIVE_LOG and "market_rules:version" in (rec.get("reasons") or [])
        ]
        assert len(version_logs) == 2
        assert all(rec["reason"] == "market_rules:version" or "market_rules:version" in rec["reasons"] for rec in version_logs)

        market["version"] = "v2"
        market["fee_conflict"] = True
        bot.S.skip_logged = {}
        bot.S.last_eval = {}
        logs.clear()
        bot.trader_eval(force=True)
        assert book.paper == []
        conflict_logs = [
            rec for name, rec in logs
            if name == skip_report.RELATIVE_LOG and "market_rules:fee_conflict" in (rec.get("reasons") or [])
        ]
        assert len(conflict_logs) == 2
    finally:
        for name, value in saved.items():
            setattr(bot.S, name, value)


def test_readme_describes_v2_and_keeps_the_configured_band():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    config = (ROOT / "config.toml").read_text(encoding="utf-8")
    assert "market_rules:version" in readme
    assert "A `v2` market is not traded." not in readme
    assert "positionIds" in readme
    assert "min_price        = 0.60" in config
    assert "max_price        = 0.635" in config
    assert "edge_threshold   = 0.065" in config
    assert "enabled = false" in config
