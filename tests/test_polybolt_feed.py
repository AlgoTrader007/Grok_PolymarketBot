"""PolyBolt Chainlink frames: parsing, TWAP60, and price-to-beat.

Fixtures follow the published Live Data Channel examples
(price.crypto and price.crypto.twap, source chainlink, symbol btcusd).
No socket is opened and no credential value is asserted from a status string.
"""
import asyncio
import json
import os
import random
from copy import deepcopy
from decimal import Decimal
from io import StringIO
from pathlib import Path

import feed

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "polybolt_chainlink.json").read_text(encoding="utf-8"))
SECRET = "clob-secret-test-value"
PASSPHRASE = "clob-pass-test-value"
CHAINLINK = "chainlink-user-test"
CREDS = {
    feed.CLOB_API_KEY: "clob-key-test-value",
    feed.CLOB_SECRET: SECRET,
    feed.CLOB_PASSPHRASE: PASSPHRASE,
    feed.CHAINLINK_API_KEY: CHAINLINK,
}


def _exact(raw: str) -> float:
    return float(Decimal(raw))


def test_recorded_spot_and_twap_frames_parse_without_e18_scaling():
    spot_snap = feed.decode(json.dumps(FIXTURE["spot_snapshot"]))
    assert spot_snap["kind"] == "prices"
    assert spot_snap["series"] == "spot"
    assert spot_snap["snapshot"] is True
    assert spot_snap["points"] == [
        {"second": 1788972880, "price": _exact("64123.50000000")},
        {"second": 1788972881, "price": _exact("64125.10000000")},
    ]
    spot_live = feed.decode(json.dumps(FIXTURE["spot_live"]))
    assert spot_live["series"] == "spot"
    assert spot_live["snapshot"] is False
    assert spot_live["points"] == [{"second": 1788973001, "price": _exact("64126.00000000")}]

    twap_snap = feed.decode(json.dumps(FIXTURE["twap_snapshot"]))
    assert twap_snap["series"] == "twap"
    assert [point["second"] for point in twap_snap["points"]] == [1788886057, 1788886058]
    assert twap_snap["points"][0]["price"] == _exact("78788.525642908795142144")
    assert twap_snap["points"][1]["price"] == _exact("78788.786579938813673472")

    twap_live = feed.decode(json.dumps(FIXTURE["twap_live"]))
    assert twap_live["points"] == [{
        "second": 1788886177,
        "price": _exact("78803.715261094101516288"),
    }]
    empty = feed.decode(json.dumps(FIXTURE["twap_empty_snapshot"]))
    assert empty["kind"] == "prices" and empty["points"] == []

    scaled = deepcopy(FIXTURE["spot_live"])
    scaled["payload"]["full_accuracy_value"] = "64126000000000000000000"
    scaled["payload"]["value"] = 64126.0
    parsed = feed.decode(json.dumps(scaled))
    assert parsed["points"][0]["price"] == _exact("64126000000000000000000")
    assert parsed["points"][0]["price"] != 64126.0

    preferred = deepcopy(FIXTURE["spot_live"])
    preferred["payload"]["value"] = 1.0
    preferred["payload"]["full_accuracy_value"] = "64126.50"
    assert feed.decode(json.dumps(preferred))["points"][0]["price"] == 64126.50


def test_non_chainlink_and_other_windows_are_ignored():
    other = deepcopy(FIXTURE["spot_live"])
    other["payload"]["source"] = "pyth"
    assert feed.decode(json.dumps(other))["kind"] == "ignore"
    other["payload"]["source"] = "chainlink"
    other["payload"]["symbol"] = "ethusd"
    assert feed.decode(json.dumps(other))["kind"] == "ignore"
    window = deepcopy(FIXTURE["twap_live"])
    window["payload"]["window_seconds"] = 30
    assert feed.decode(json.dumps(window))["kind"] == "ignore"
    assert feed.decode("PING")["kind"] == "ignore"
    assert feed.decode("{")["kind"] == "ignore"


def test_twap_lands_on_the_window_end_second_and_price_to_beat_uses_the_start_second():
    twap, recv = {}, {}
    spot, spot_recv = {}, {}
    start = 1788886057
    end = 1788886177
    feed.apply_prices(spot, twap, spot_recv, recv, feed.decode(json.dumps(FIXTURE["twap_snapshot"])), start + 1)
    feed.apply_prices(spot, twap, spot_recv, recv, feed.decode(json.dumps(FIXTURE["spot_live"])), start + 1)
    fresh = feed.lock_price_to_beat(twap, recv, start, 6, "polybolt")
    assert fresh["fresh"] is True
    assert fresh["src"] == "polybolt_twap60@start"
    assert fresh["ptb"] == _exact("78788.525642908795142144")
    assert fresh["ptb"] != spot.get(1788973001)

    late_twap, late_recv = {}, {}
    feed.apply_prices({}, late_twap, {}, late_recv, feed.decode(json.dumps(FIXTURE["twap_snapshot"])), start + 30)
    late = feed.lock_price_to_beat(late_twap, late_recv, start, 6, "polybolt")
    assert late["fresh"] is False
    assert late["src"] == "polybolt_twap60_late"
    assert late["ptb"] == fresh["ptb"]

    feed.apply_prices({}, twap, {}, recv, feed.decode(json.dumps(FIXTURE["twap_live"])), end + 1)
    assert feed.twap_at(twap, end) == _exact("78803.715261094101516288")
    assert feed.lock_price_to_beat({}, {}, start, 6, "polybolt") is None
    rtds = feed.lock_price_to_beat(twap, recv, start, 6, "rtds")
    assert rtds["src"] == "rtds_twap60@start"


def test_late_snapshot_does_not_become_fresh_when_the_same_second_arrives_again():
    start = 1788886057
    twap, recv = {}, {}
    event = feed.decode(json.dumps(FIXTURE["twap_snapshot"]))
    feed.apply_prices({}, twap, {}, recv, event, start + 30)
    feed.apply_prices({}, twap, {}, recv, event, start + 1)
    locked = feed.lock_price_to_beat(twap, recv, start, 6, "polybolt")
    assert locked["fresh"] is False
    assert recv[start] == start + 30


def test_auth_and_subscribe_frames_match_the_published_shape():
    auth = feed.auth_message(CREDS)
    assert auth == {
        "op": "auth",
        "rid": "a1",
        "auth": {
            "apiKey": CREDS[feed.CLOB_API_KEY],
            "secret": SECRET,
            "passphrase": PASSPHRASE,
        },
        "chainlink_api_key": CHAINLINK,
    }
    assert "chainlinkApiKey" not in auth
    subscribe = feed.subscribe_message()
    assert subscribe == {
        "op": "subscribe",
        "rid": "s1",
        "subscriptions": [
            {"channel": "price.crypto", "filter": {"symbol": "btcusd", "provider": "chainlink"}},
            {"channel": "price.crypto.twap", "filter": {"symbol": "btcusd", "window_seconds": 60, "provider": "chainlink"}},
        ],
    }
    assert feed.POLYBOLT_WS == "wss://ws-live-v2.polymarket.com/ws"


def test_credential_report_is_yes_or_no_and_never_contains_the_values():
    missing = feed.credential_report({})
    assert missing["present"] == "no"
    assert feed.CHAINLINK_API_KEY in missing["missing"]
    assert SECRET not in feed.credential_status(missing)
    bad = dict(CREDS)
    bad[feed.CHAINLINK_API_KEY] = "not a token"
    report = feed.credential_report(bad)
    assert report["present"] == "no"
    assert report["bad_shape"] == [feed.CHAINLINK_API_KEY]
    status = feed.credential_status(report)
    assert "invalid POLYMARKET_CHAINLINK_API_KEY" in status
    assert "not a token" not in status
    assert feed.credentials(bad) is None
    ready = feed.credential_report(CREDS)
    assert ready == {"present": "yes", "missing": [], "bad_shape": []}
    assert SECRET not in json.dumps(ready)
    assert feed.credentials(CREDS)[feed.CLOB_SECRET] == SECRET


def test_reconnect_delays_follow_the_close_codes():
    rng = random.Random(1)
    assert feed.reconnect_delay("auth", 0, rng) == 60.0
    assert feed.reconnect_delay("policy", 3, rng) == 60.0
    drain = feed.reconnect_delay("draining", 0, random.Random(2))
    assert 0.25 <= drain <= 10.0
    limited = feed.reconnect_delay("rate_limit", 0, random.Random(3), retry_after=4)
    assert 4.0 <= limited <= 9.0
    transient = feed.reconnect_delay("transient", 0, random.Random(4))
    assert 0.25 <= transient <= 1.0
    later = feed.reconnect_delay("transient", 10, random.Random(5))
    assert 0.25 <= later <= 30.0
    refused = type("Handshake", (), {"status_code": 401})()
    described = feed.disconnect_result(refused)
    assert described["kind"] == "auth"
    assert described["status"] == "http_401"
    assert SECRET not in json.dumps(described)


class _ScriptedSocket:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        if not self.incoming:
            closed = ConnectionError("socket closed")
            closed.code = 1006
            raise closed
        item = self.incoming.pop(0)
        if isinstance(item, str):
            return item
        return json.dumps(item)


def test_session_auths_then_subscribes_and_applies_recorded_prices():
    socket = _ScriptedSocket([
        {"op": "authed", "rid": "a1"},
        {"op": "subscribed", "channel": "price.crypto", "rid": "s1", "provider": "chainlink"},
        {"op": "subscribed", "channel": "price.crypto.twap", "rid": "s1", "provider": "chainlink"},
        FIXTURE["spot_snapshot"],
        FIXTURE["twap_live"],
        {"v": 1, "channel": "price.crypto", "seq": 4, "ts": 1788973002000, "dropped": 1, "payload": {
            "symbol": "btcusd", "value": 1, "full_accuracy_value": "64127.25",
            "timestamp": 1788973002000, "source": "chainlink",
        }},
    ])
    seen = []

    def collect(event):
        seen.append(event)

    result = asyncio.run(feed.run_connection(socket, CREDS, collect, auth_timeout_s=2, recv_timeout_s=2))
    assert [frame["op"] for frame in socket.sent] == ["auth", "subscribe"]
    assert socket.sent[0]["chainlink_api_key"] == CHAINLINK
    assert socket.sent[1]["subscriptions"][1]["filter"]["window_seconds"] == 60
    spot, twap, spot_recv, twap_recv = {}, {}, {}, {}
    for event in seen:
        if event["kind"] == "prices":
            feed.apply_prices(spot, twap, spot_recv, twap_recv, event, 1788886178)
    assert spot[1788972880] == _exact("64123.50000000")
    assert twap[1788886177] == _exact("78803.715261094101516288")
    assert any(event.get("seq_gap") or (event.get("dropped") or 0) > 0 for event in seen)
    blob = json.dumps({"events": seen, "result": result})
    assert SECRET not in blob
    assert PASSPHRASE not in blob
    assert CHAINLINK not in blob
    assert result["status"] == "closed_1006"


def test_auth_failure_does_not_subscribe_or_echo_credentials():
    socket = _ScriptedSocket([{"op": "error", "code": "auth_invalid", "rid": "a1"}])
    seen = []
    result = asyncio.run(feed.run_connection(socket, CREDS, seen.append, auth_timeout_s=2, recv_timeout_s=2))
    assert [frame["op"] for frame in socket.sent] == ["auth"]
    assert result["status"] == "auth_invalid"
    assert result["kind"] == "auth"
    assert SECRET not in json.dumps({"events": seen, "result": result})


def test_check_reports_feed_source_and_creds_without_values():
    import bot
    code, text = bot.format_check(
        {"live": {"enabled": False}, "trader": {}, "feed": {"source": "polybolt"}},
        dict(CREDS),
        kill_exists=False,
        env_file_exists=True,
    )
    assert code == 0
    assert "mode: paper" in text
    assert "orders: not sent" in text
    assert "feed.source: polybolt" in text
    assert "feed.creds: yes" in text
    assert "feed.status: credentials present" in text
    assert SECRET not in text
    assert PASSPHRASE not in text
    assert CHAINLINK not in text
    missing_code, missing = bot.format_check(
        {"live": {"enabled": False}, "feed": {"source": "polybolt"}},
        {},
        kill_exists=False,
        env_file_exists=False,
    )
    assert missing_code == 1
    assert "feed.creds: no" in missing
    assert "missing POLYMARKET_CLOB_API_KEY" in missing
    assert "orders: not sent" in missing
    legacy_code, legacy = bot.format_check(
        {"live": {"enabled": False}, "feed": {"source": "rtds"}},
        {},
        kill_exists=False,
        env_file_exists=False,
    )
    assert legacy_code == 0
    assert "feed.source: rtds" in legacy
    assert "feed.creds: no" in legacy
    assert "legacy RTDS" in legacy


def test_missing_credentials_do_not_open_a_socket(monkeypatch):
    import bot
    previous = bot.S.shutdown
    bot.S.shutdown = False
    bot.S.feed_status = "starting"
    calls = {"sleeps": 0, "connects": 0}

    async def stop(_seconds):
        calls["sleeps"] += 1
        bot.S.shutdown = True

    def refuse(*_args, **_kwargs):
        calls["connects"] += 1
        raise AssertionError("socket opened without credentials")

    monkeypatch.setattr(bot, "_sleep_interruptible", stop)
    monkeypatch.setattr(bot.persist, "load_env_file", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(bot.websockets, "connect", refuse)
    saved = {name: os.environ.pop(name, None) for name in feed.CREDENTIAL_NAMES}
    try:
        asyncio.run(bot.polybolt_loop())
    finally:
        bot.S.shutdown = previous
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value
    assert calls["sleeps"] == 1
    assert calls["connects"] == 0
    assert bot.S.feed_creds == "no"
    assert "missing" in bot.S.feed_status
    assert SECRET not in bot.S.feed_status


def test_view_keeps_feed_lag_and_shows_spot_and_feed_status(tmp_path):
    import view
    from rich.console import Console

    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "mode": "paper",
        "live_reason": "live_disabled",
        "kill": False,
        "realized_pnl": 0,
        "n_trades": 0,
        "n_wins": 0,
        "updated_la": "2026-12-04T00:15:00.000-05:00",
        "pid": 1,
        "feed_source": "polybolt",
        "feed_status": "live",
        "feed_creds": "yes",
        "eval": {
            "slug": "btc-updown-5m-1",
            "secs_left": 40,
            "spot": 64126.0,
            "twap": 64120.5,
            "K": 64100.25,
            "feed_lag": 1.5,
            "method": "gbm_twap",
            "blocked": [],
            "status": "waiting (price-to-beat/sigma/feed)",
        },
    }), encoding="utf-8")
    buf = StringIO()
    Console(file=buf, force_terminal=False, width=220, color_system=None).print(view.render(path))
    text = buf.getvalue()
    assert "64126.00" in text
    assert "64120.50" in text
    assert "64100.25" in text
    assert "feed lag 1.5s" in text
    assert "polybolt" in text
    assert "live" in text
    assert "00:15:00-05:00" in text


def test_docs_name_the_polybolt_env_vars_and_the_check_command():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    config = (ROOT / "config.toml").read_text(encoding="utf-8")
    for name in feed.CREDENTIAL_NAMES:
        assert name in readme
        assert name in example
        assert f"{name}=your-" not in example
        assert f"{name}=" in example
    assert 'source = "polybolt"' in config
    assert "python bot.py --check" in readme
    assert "python -u bot.py" in readme
    assert "view.py" in readme
    assert "wss://ws-live-v2.polymarket.com/ws" in readme
    assert ".ps1" not in readme.lower()
    assert ".bat" not in readme.lower()
