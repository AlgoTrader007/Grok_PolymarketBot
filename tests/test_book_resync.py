"""REST book resync reads book_resync_s. The entry gate uses max_book_age_s."""
import asyncio
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


class _StopLoop(Exception):
    pass


class _Resp:
    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def json(self, content_type=None):
        return self.body


class _Session:
    def __init__(self, body=None, error=None):
        self.body = {
            "bids": [{"price": "0.40", "size": "10"}],
            "asks": [{"price": "0.61", "size": "30"}],
        } if body is None else body
        self.error = error
        self.calls = []

    def get(self, url, timeout=None):
        self.calls.append((url, getattr(timeout, "total", None)))
        if self.error is not None:
            raise self.error
        return _Resp(self.body)


@pytest.fixture
def bot_state():
    import bot
    saved = (dict(bot.S.markets), dict(bot.S.books), bot.TC["book_resync_s"])
    try:
        yield bot
    finally:
        markets, books, resync = saved
        bot.S.markets.clear()
        bot.S.markets.update(markets)
        bot.S.books.clear()
        bot.S.books.update(books)
        bot.TC["book_resync_s"] = resync


def _run_passes(bot, session, passes, monkeypatch):
    seen = {"n": 0}

    async def stop(seconds):
        seen["n"] += 1
        assert seconds == bot.BOOK_REST_POLL_S
        if seen["n"] >= passes:
            raise _StopLoop

    monkeypatch.setattr(bot.asyncio, "sleep", stop)
    with pytest.raises(_StopLoop):
        asyncio.run(bot.book_rest_loop(session))


def test_resync_threshold_comes_from_config_and_skips_a_fresh_book(bot_state, monkeypatch):
    bot = bot_state
    # 4s, not the shipped 3s, so a 3.2s book stays quiet only if the loop reads config.
    bot.TC["book_resync_s"] = 4
    now = time.time()
    cur = int(now) - int(now) % bot.WIN
    nxt = cur + bot.WIN
    fresh_t = now - 3.2
    bot.S.markets[cur] = {"up": "up-tok", "down": "down-tok", "slug": "cur"}
    bot.S.markets[nxt] = {"up": "next-up", "down": "next-down", "slug": "next"}
    bot.S.books["up-tok"] = {"t": now - 4.2, "bids": {}, "asks": {}}
    bot.S.books["down-tok"] = {"t": fresh_t, "bids": {}, "asks": {}}
    bot.S.books["next-up"] = {"t": now - 10, "bids": {}, "asks": {}}
    bot.S.books["other"] = {"t": now - 100, "bids": {}, "asks": {}}

    session = _Session()
    _run_passes(bot, session, 2, monkeypatch)

    urls = [url for url, _timeout in session.calls]
    assert urls == [
        bot.CLOB_BOOK + "up-tok",
        bot.CLOB_BOOK + "next-up",
        bot.CLOB_BOOK + "next-down",
    ]
    assert all(timeout == 5 for _url, timeout in session.calls)
    assert bot.S.books["down-tok"]["t"] == fresh_t
    assert bot.S.books["up-tok"]["asks"][0.61] == 30
    assert "other" not in "".join(urls)
    assert bot.BOOK_REST_POLL_S <= 1


def test_book_rest_error_is_logged_and_not_retried_inside_the_interval(bot_state, monkeypatch):
    bot = bot_state
    bot.TC["book_resync_s"] = 4
    now = time.time()
    cur = int(now) - int(now) % bot.WIN
    bot.S.markets[cur] = {"up": "up-tok", "down": "down-tok", "slug": "cur"}
    bot.S.books["up-tok"] = {"t": now - 20, "bids": {}, "asks": {}}
    bot.S.books["down-tok"] = {"t": now, "bids": {}, "asks": {}}
    logged = []
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logged.append((name, rec)))

    session = _Session(error=RuntimeError("clob down"))
    _run_passes(bot, session, 2, monkeypatch)

    assert len(session.calls) == 1
    assert session.calls[0] == (bot.CLOB_BOOK + "up-tok", 5)
    assert logged[0][0] == "events.jsonl"
    assert logged[0][1]["type"] == "book_rest_error"
    assert "clob down" in logged[0][1]["err"]


def test_clob_markets_refresh_stays_on_a_30s_timer(bot_state, monkeypatch):
    bot = bot_state
    now = time.time()
    cur = int(now) - int(now) % bot.WIN
    market = {
        "up": "up-tok", "down": "down-tok", "slug": "cur",
        "condition_id": "cond-1", "_clob_at": now,
    }
    bot.S.markets[cur] = market
    bot.S.books["up-tok"] = {"t": now, "bids": {}, "asks": {}}
    bot.S.books["down-tok"] = {"t": now, "bids": {}, "asks": {}}
    logged = []
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logged.append(rec))
    session = _Session(body={})
    phase = {"n": 0}
    stale = {"t": None}

    async def stop(seconds):
        phase["n"] += 1
        assert seconds == bot.BOOK_REST_POLL_S
        if phase["n"] == 1:
            # Windows time.time() can repeat a timestamp inside a fast test.
            stale["t"] = time.time() - 31
            market["_clob_at"] = stale["t"]
            return
        if phase["n"] >= 3:
            raise _StopLoop

    monkeypatch.setattr(bot.asyncio, "sleep", stop)
    with pytest.raises(_StopLoop):
        asyncio.run(bot.book_rest_loop(session))

    urls = [url for url, timeout in session.calls]
    assert urls == ["https://clob.polymarket.com/clob-markets/cond-1"]
    assert session.calls[0][1] == 5
    assert logged == []
    assert market["_clob_at"] != stale["t"]
    assert market["_clob_at"] >= now


def test_book_resync_must_be_shorter_than_max_book_age():
    import bot
    assert bot.TC["book_resync_s"] == 3
    assert bot.TC["max_book_age_s"] == 8
    assert bot.CFG["live"]["enabled"] is False
    bot.validate_book_timing({"book_resync_s": 3, "max_book_age_s": 8})
    bot.validate_book_timing(bot.TC)
    with pytest.raises(bot.ConfigError, match="must be less than"):
        bot.validate_book_timing({"book_resync_s": 8, "max_book_age_s": 8})
    with pytest.raises(bot.ConfigError, match="must be less than"):
        bot.validate_book_timing({"book_resync_s": 30, "max_book_age_s": 8})
    with pytest.raises(bot.ConfigError, match="must be numbers"):
        bot.validate_book_timing({"max_book_age_s": 8})
    with pytest.raises(bot.ConfigError, match="must be numbers"):
        bot.validate_book_timing({"book_resync_s": "fast", "max_book_age_s": 8})


def test_risk_report_stale_ticks_use_configured_book_age():
    import risk_report
    assert risk_report.book_age_limit() == 8
    assert risk_report.tick_book_is_stale({"sides": {"Up": {"book_age": 8.1}}}, 8)
    assert not risk_report.tick_book_is_stale({"sides": {"Down": {"book_age": 7.9}}}, 8)
    assert not risk_report.tick_book_is_stale({"sides": {"Up": {}}}, 8)


def test_readme_documents_the_book_resync_keys():
    config = (ROOT / "config.toml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "max_book_age_s   = 8" in config
    assert "book_resync_s    = 3" in config
    assert "enabled = false" in config
    assert "book_resync_s" in readme
    assert "max_book_age_s" in readme
    assert "8 second book-age gate" in readme
