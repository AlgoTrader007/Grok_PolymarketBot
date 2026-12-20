"""Millisecond latency on live submit, including reject, error, timeout, and restart."""
import asyncio
import json
from decimal import Decimal

import live_exec
from live_exec import Engine, ExecutionBook

LIMITS = {
    "ready": True,
    "requested": True,
    "reasons": [],
    "order_type": "FOK",
    "max_open_cost_usd": 75,
    "max_attempts": 2,
    "submit_timeout_s": 5,
    "geoblock_max_age_s": 30,
    "kill_env": False,
    "reconcile_delay_s": 0,
    "reconcile_attempts": 1,
    "unknown_expire_s": 3600,
    "balance_max_age_s": 15,
}
SPEC = {
    "slug": "btc-updown-5m-1700000000",
    "start": 1700000000,
    "end": 1700000300,
    "side": "Up",
    "token_id": "123",
    "stake_usd": 15,
    "limit_price": 0.50,
    "fee_rate": 0.07,
    "fee_exp": 1,
    "fair_prob": 0.6,
    "edge": 0.08,
    "entry_time_la": "2026-11-10T12:00:00.000-08:00",
    "planned_shares": 30,
    "planned_vwap": 0.50,
    "planned_cost_usd": 15,
    "planned_best_ask": 0.50,
    "planned_limit_price": 0.51,
    "planned_edge": 0.08,
    "order_type": "FOK",
    "depth_cushion_mult": 1.5,
    "latency": {"book_age_ms": 12.34, "feed_age_ms": 56.78},
}
LATENCY_KEYS = (
    "book_age_ms",
    "feed_age_ms",
    "queue_wait_ms",
    "prepare_ms",
    "post_order_ms",
    "total_submit_ms",
)


class MonoClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance_ms(self, ms):
        self.now += float(ms) / 1000.0


class FakeBroker:
    def __init__(self, clock=None, prepare_ms=8.25, post_ms=41.5):
        self.placed = 0
        self.prepared = 0
        self.mode = "match"
        self.client = object()
        self.geo = {"blocked": False, "country": "NL", "region": "NH"}
        self.closed = False
        self.orders = {}
        self.trades = []
        self.clock = clock
        self.prepare_ms = prepare_ms
        self.post_ms = post_ms
        self.error = None

    def _advance(self, ms):
        if self.clock is not None:
            self.clock.advance_ms(ms)

    async def geoblock(self):
        return dict(self.geo)

    async def closed_only(self):
        return self.closed

    async def prepare_buy(self, **kwargs):
        self.prepared += 1
        self._advance(self.prepare_ms)
        return {
            "signed": {"signature": "0xshould-never-be-stored"},
            "salt": 7,
            "signed_maker": 15_000_000,
            "signed_taker": 30_000_000,
            "limit_price": kwargs["max_price"],
            "amount": kwargs["amount"],
        }

    async def post(self, prepared):
        self.placed += 1
        self._advance(self.post_ms)
        if self.mode == "timeout":
            raise TimeoutError("lost response")
        if self.mode == "explode":
            raise RuntimeError("clob down")
        if self.mode == "hang":
            await asyncio.sleep(5)
            return {
                "disposition": "accepted", "order_id": "oid-late", "status": "matched",
                "fill": {"shares": Decimal("30"), "cost_usd": Decimal("15"), "basis": "human"},
            }
        if self.mode == "reject":
            return {
                "disposition": "rejected", "order_id": None, "status": "rejected",
                "error": self.error if self.error is not None else "fok_not_filled", "fill": None,
            }
        return {
            "disposition": "accepted", "order_id": "oid-full", "status": "matched",
            "fill": {"shares": Decimal("30"), "cost_usd": Decimal("15"), "basis": "human"},
        }

    async def get_order(self, order_id):
        return self.orders.get(order_id)

    async def list_open_orders(self, asset_id):
        return [order for order in self.orders.values() if order.get("asset_id") == asset_id]

    async def list_trades(self, asset_id, after):
        return list(self.trades)

    async def cancel_all(self):
        return {"canceled": ["oid"], "not_canceled": {}}


def _engine(tmp_path, broker=None, clock=None):
    live_exec.forget_intent_created()
    book = ExecutionBook(tmp_path / "execution_state.json", tmp_path / "KILL")
    broker = broker or FakeBroker(clock=clock)
    return Engine(book, broker, dict(LIMITS)), book, broker


def _assert_latency_shape(latency):
    assert isinstance(latency, dict)
    assert tuple(latency) == LATENCY_KEYS or set(LATENCY_KEYS) <= set(latency)
    for key in LATENCY_KEYS:
        value = latency[key]
        if value is None:
            continue
        assert isinstance(value, float)
        assert value == round(value, 2)


def _persisted_intent(tmp_path, intent_id):
    saved = json.loads((tmp_path / "execution_state.json").read_text(encoding="utf-8"))
    blob = json.dumps(saved)
    assert "created_perf" not in blob
    assert "_perf" not in blob
    for intent in saved["intents"]:
        if intent["id"] == intent_id:
            return intent
    raise AssertionError(intent_id)


def test_successful_fill_records_latency_on_intent_and_logs(tmp_path, monkeypatch):
    import bot

    clock = MonoClock()
    monkeypatch.setattr(live_exec, "perf_counter", clock)
    engine, book, broker = _engine(tmp_path, clock=clock)
    intent = book.begin_intent(SPEC, 2)
    clock.advance_ms(7.5)
    result = asyncio.run(engine.submit(intent["id"]))
    latency = result["latency"]
    _assert_latency_shape(latency)
    assert result["status"] == "filled"
    assert latency["book_age_ms"] == 12.34
    assert latency["feed_age_ms"] == 56.78
    assert latency["queue_wait_ms"] == 7.5
    assert latency["prepare_ms"] == 8.25
    assert latency["post_order_ms"] == 41.5
    assert latency["total_submit_ms"] == 57.25
    stored = book._intent(intent["id"])["latency"]
    assert stored == latency
    persisted = _persisted_intent(tmp_path, intent["id"])
    assert persisted["latency"] == latency
    submit_row = bot._live_attempt_log("live_submit", intent["id"], result)
    quality_row = bot._live_attempt_log("live_fill_quality", intent["id"], {
        "status": result["status"],
        "reason": result.get("reason"),
        "order_id": result.get("order_id"),
        "slug": result.get("slug"),
        "side": result.get("side"),
        "fill_quality": result.get("fill_quality"),
        "latency": result.get("latency"),
    })
    assert submit_row["latency"] == latency
    assert quality_row["latency"] == latency
    assert submit_row["share_fill_ratio"] == 1
    assert broker.placed == 1


def test_latency_is_recorded_on_reject_exception_and_timeout(tmp_path, monkeypatch):
    clock = MonoClock()
    monkeypatch.setattr(live_exec, "perf_counter", clock)

    reject_engine, reject_book, reject_broker = _engine(tmp_path / "reject", clock=clock)
    reject_broker.mode = "reject"
    rejected = reject_book.begin_intent(SPEC, 2)
    clock.advance_ms(3.25)
    reject_result = asyncio.run(reject_engine.submit(rejected["id"]))
    assert reject_result["status"] == "rejected"
    assert reject_result["latency"]["queue_wait_ms"] == 3.25
    assert reject_result["latency"]["prepare_ms"] == 8.25
    assert reject_result["latency"]["post_order_ms"] == 41.5
    assert reject_result["latency"]["total_submit_ms"] == 53.0
    _persisted_intent(tmp_path / "reject", rejected["id"])

    explode_engine, explode_book, explode_broker = _engine(tmp_path / "explode", clock=clock)
    explode_broker.mode = "explode"
    exploded = explode_book.begin_intent(SPEC, 2)
    clock.advance_ms(4.0)
    explode_result = asyncio.run(explode_engine.submit(exploded["id"]))
    assert explode_result["status"] == "submit_unknown"
    assert explode_result["reason"] == "submit_error:RuntimeError"
    assert explode_result["latency"]["queue_wait_ms"] == 4.0
    assert explode_result["latency"]["prepare_ms"] == 8.25
    assert explode_result["latency"]["post_order_ms"] == 41.5
    assert explode_result["latency"]["total_submit_ms"] == 53.75

    hang_clock = MonoClock(start=2000.0)
    monkeypatch.setattr(live_exec, "perf_counter", hang_clock)
    hang_engine, hang_book, hang_broker = _engine(
        tmp_path / "hang", FakeBroker(clock=hang_clock, prepare_ms=2.0, post_ms=0.0), hang_clock,
    )
    hang_engine.limits["submit_timeout_s"] = 0.05
    hang_broker.mode = "hang"
    hung = hang_book.begin_intent(SPEC, 2)
    hang_clock.advance_ms(1.5)
    hang_result = asyncio.run(hang_engine.submit(hung["id"]))
    assert hang_result["status"] == "submit_unknown"
    assert hang_result["reason"] == "submit_timeout"
    assert hang_result["latency"]["queue_wait_ms"] == 1.5
    assert hang_result["latency"]["prepare_ms"] == 2.0
    assert hang_result["latency"]["post_order_ms"] is not None
    assert hang_result["latency"]["post_order_ms"] >= 0
    assert hang_result["latency"]["total_submit_ms"] is not None
    assert hang_broker.placed == 1
    _persisted_intent(tmp_path / "hang", hung["id"])


def test_restarted_intent_without_perf_timestamps_leaves_queue_and_total_none(tmp_path, monkeypatch):
    clock = MonoClock()
    monkeypatch.setattr(live_exec, "perf_counter", clock)
    engine, book, broker = _engine(tmp_path, clock=clock)
    intent = book.begin_intent(SPEC, 2)
    saved = json.loads((tmp_path / "execution_state.json").read_text(encoding="utf-8"))
    assert saved["intents"][0]["latency"]["book_age_ms"] == 12.34
    assert "created_perf" not in json.dumps(saved)

    live_exec.forget_intent_created()
    restarted = ExecutionBook(tmp_path / "execution_state.json", tmp_path / "KILL")
    assert restarted.load()
    follow = Engine(restarted, broker, dict(LIMITS))
    clock.advance_ms(9.0)
    result = asyncio.run(follow.submit(intent["id"]))
    latency = result["latency"]
    assert result["status"] == "filled"
    assert latency["book_age_ms"] == 12.34
    assert latency["feed_age_ms"] == 56.78
    assert latency["queue_wait_ms"] is None
    assert latency["total_submit_ms"] is None
    assert latency["prepare_ms"] == 8.25
    assert latency["post_order_ms"] == 41.5
    persisted = _persisted_intent(tmp_path, intent["id"])
    assert persisted["latency"]["queue_wait_ms"] is None
    assert persisted["latency"]["total_submit_ms"] is None


def test_execution_loop_wakes_on_a_queued_intent_without_the_idle_sleep(tmp_path, monkeypatch):
    import bot

    engine, book, broker = _engine(tmp_path)
    logs = []
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logs.append((name, rec)))
    monkeypatch.setattr(bot, "EXECUTION_IDLE_S", 5.0)
    real_sleep = asyncio.sleep

    async def guarded_sleep(delay, *args, **kwargs):
        if delay == 0.2:
            await asyncio.Event().wait()
        return await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(bot.asyncio, "sleep", guarded_sleep)

    saved = {
        "book": bot.S.book,
        "engine": bot.S.engine,
        "limits": bot.S.limits,
        "mode": bot.S.mode,
        "live_reason": bot.S.live_reason,
        "pending_submits": list(bot.S.pending_submits),
        "shutdown": bot.S.shutdown,
        "submit_wake": bot.S.submit_wake,
        "positions": list(bot.S.positions),
    }

    async def run():
        bot.S.book = book
        bot.S.engine = engine
        bot.S.limits = dict(LIMITS)
        bot.S.mode = "live"
        bot.S.pending_submits = []
        bot.S.shutdown = False
        bot.S.submit_wake = None
        submitted = asyncio.Event()
        real_submit = engine.submit

        async def wrapped(intent_id):
            result = await real_submit(intent_id)
            submitted.set()
            return result

        engine.submit = wrapped
        task = asyncio.create_task(bot.execution_loop())
        try:
            for _ in range(50):
                if bot.S.submit_wake is not None:
                    break
                await real_sleep(0)
            await real_sleep(0)
            intent = book.begin_intent(SPEC, 2)
            bot.queue_pending_submit(intent["id"])
            await asyncio.wait_for(submitted.wait(), timeout=1.0)
            assert broker.placed == 1
            assert book._intent(intent["id"])["status"] == "filled"
            assert any(name == "trades.jsonl" and rec.get("type") == "live_submit" for name, rec in logs)
            row = next(rec for name, rec in logs if name == "trades.jsonl" and rec.get("type") == "live_submit")
            _assert_latency_shape(row["latency"])
            assert row["latency"]["prepare_ms"] is not None
            assert row["latency"]["post_order_ms"] is not None
        finally:
            bot.S.shutdown = True
            if bot.S.submit_wake is not None:
                bot.S.submit_wake.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        bot.S.book = saved["book"]
        bot.S.engine = saved["engine"]
        bot.S.limits = saved["limits"]
        bot.S.mode = saved["mode"]
        bot.S.live_reason = saved["live_reason"]
        bot.S.pending_submits = saved["pending_submits"]
        bot.S.shutdown = saved["shutdown"]
        bot.S.submit_wake = saved["submit_wake"]
        bot.S.positions = saved["positions"]


def test_trader_eval_records_book_and_feed_age_on_the_live_intent(tmp_path, monkeypatch):
    import bot

    logs = []
    monkeypatch.setattr(bot, "jlog", lambda name, rec: logs.append((name, rec)))
    monkeypatch.setattr(bot, "LADDER", None)
    start = 1_699_999_800
    now = 1_699_999_830.0
    monkeypatch.setattr(bot.time, "time", lambda: now)
    feed_ts = now - 0.25
    monkeypatch.setattr(bot, "compute_fair", lambda _mk: {
        "K": 100, "spot": 100, "spot_now": 100, "nowcast": False, "cb": None,
        "twap": 100, "data_ts": feed_ts, "tau": 60, "p_up": 0.90, "method": "gbm_twap",
    })
    book = ExecutionBook(tmp_path / "execution_state.json", tmp_path / "KILL")
    saved = {
        "book": bot.S.book, "markets": bot.S.markets, "books": bot.S.books,
        "spot": bot.S.spot, "spot_recv": bot.S.spot_recv, "sigma": bot.S.sigma,
        "last_eval": bot.S.last_eval, "limits": bot.S.limits, "mode": bot.S.mode,
        "engine": bot.S.engine, "pending_submits": list(bot.S.pending_submits),
        "skip_logged": dict(bot.S.skip_logged), "submit_wake": bot.S.submit_wake,
    }
    up, down = "up-token", "down-token"
    try:
        live_exec.forget_intent_created()
        bot.S.book = book
        bot.S.markets = {start: {
            "slug": f"btc-updown-5m-{start}", "start": start, "end": start + 300,
            "up": up, "down": down, "fee_rate": 0.07, "fee_exp": 1,
            "ptb_fresh": True, "accepting": True, "version": "v1",
            "tick": "0.01", "min_order_size": 5,
        }}
        bot.S.books = {
            up: {"asks": {0.62: 100.0}, "bids": {0.20: 10.0}, "t": now - 0.04, "exch_ts": now,
                 "tick": "0.01", "min_order_size": 5},
            down: {"asks": {0.90: 100.0}, "bids": {}, "t": now, "exch_ts": now,
                   "tick": "0.01", "min_order_size": 5},
        }
        bot.S.spot = {sec: 100.0 for sec in range(start, int(now) + 1)}
        bot.S.spot_recv = {feed_ts: now}
        bot.S.sigma = 1e-4
        bot.S.last_eval = {}
        bot.S.skip_logged = {}
        bot.S.limits = {
            "requested": True, "max_attempts": 2, "max_open_cost_usd": 250,
            "kill_env": False, "order_type": "FOK",
        }
        bot.S.mode = "live"
        bot.S.engine = type("E", (), {"entry_allowed": True, "balance_usd": None, "allowance_usd": None})()
        bot.S.pending_submits = []
        bot.S.submit_wake = asyncio.Event()
        bot.trader_eval(force=True)
        assert len(book.intents) == 1
        latency = book.intents[0]["latency"]
        assert latency["book_age_ms"] == 40.0
        assert latency["feed_age_ms"] == 250.0
        assert latency["queue_wait_ms"] is None
        assert bot.S.pending_submits == [book.intents[0]["id"]]
        assert bot.S.submit_wake.is_set()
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
        bot.S.submit_wake = saved["submit_wake"]
