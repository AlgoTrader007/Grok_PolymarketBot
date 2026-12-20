#!/usr/bin/env python3
"""polybtc — Scout/Trader/Settler for Polymarket 5-minute BTC Up/Down.

Paper mode is the default. Live orders are sent only after the operator sets
live.enabled and POLYBTC_LIVE_CONFIRM=YES on that machine. Public data:
  * Chainlink BTC/USD spot + TWAP60 via PolyBolt (wss://ws-live-v2.polymarket.com/ws).
    [feed] source = "rtds" still selects the legacy RTDS socket.
  * Market discovery via Gamma API (gamma-api.polymarket.com/events?slug=btc-updown-5m-<start>)
  * Order books via CLOB market websocket + REST /book
Live orders use the official polymarket-client against https://clob.polymarket.com.
There is no proxy, no geoblock bypass, and no order when eligibility checks fail.
"""
import argparse, asyncio, json, math, os, random, signal, sys, time, tomllib
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import aiohttp, websockets
import feed
import gates
import ladder
import live_exec
import model
import persist
import settlement
import skip_report
import trade_store

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = tomllib.load(open(os.path.join(HERE, "config.toml"), "rb"))
TC, SC, AC = CFG["trader"], CFG["scout"], CFG["app"]


class ConfigError(ValueError):
    """config.toml failed a startup check."""


def validate_book_timing(trader) -> None:
    """Require book_resync_s < max_book_age_s.

    A quiet book is REST-resynced from book_resync_s. The entry gate rejects a
    book older than max_book_age_s. The resync interval has to be shorter so a
    valid book is refreshed before that gate can reject it.
    """
    try:
        resync = float(trader["book_resync_s"])
        max_age = float(trader["max_book_age_s"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(
            "config error: [trader] book_resync_s and max_book_age_s must be numbers"
        ) from exc
    if not resync < max_age:
        raise ConfigError(
            "config error: book_resync_s "
            f"({resync:g}) must be less than max_book_age_s ({max_age:g})"
        )


validate_book_timing(TC)


def validate_trader_fill(trader) -> None:
    """Require a depth cushion of at least 1 and a whole number of extra ticks.

    Missing keys are valid. The gate then uses 1.5 and 1. A present value that
    is not a number >= 1, or not an integer >= 0, refuses to start.
    """
    trader = trader or {}
    if "depth_cushion_mult" in trader:
        raw = trader["depth_cushion_mult"]
        if (
            isinstance(raw, bool)
            or not isinstance(raw, (int, float))
            or not math.isfinite(float(raw))
            or float(raw) < 1
        ):
            raise ConfigError(
                "config error: [trader] depth_cushion_mult must be a number >= 1.0"
            )
    if "limit_price_extra_ticks" in trader:
        raw = trader["limit_price_extra_ticks"]
        whole = False
        if isinstance(raw, bool):
            whole = False
        elif isinstance(raw, int):
            whole = raw >= 0
        elif isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
            whole = raw >= 0
        if not whole:
            raise ConfigError(
                "config error: [trader] limit_price_extra_ticks must be an integer >= 0"
            )


validate_trader_fill(TC)
TZ = ZoneInfo(AC["timezone"])
LOG = os.path.join(HERE, AC["log_dir"])
os.makedirs(LOG, exist_ok=True)
# Compounded profits ladder (off unless [ladder] enabled = true). See ladder.py.
LADDER = ladder.Ladder(CFG.get("ladder"), LOG) if (CFG.get("ladder") or {}).get("enabled") else None
_ladder_last = {"state": None, "stake": None, "applied": None, "clamp": None}


def _ladder_mode() -> str:
    """paper or live. live_blocked still counts live rows when the CSV records mode."""
    mode = str(getattr(S, "mode", "paper") or "paper")
    if mode.startswith("live"):
        return "live"
    return "paper"


def open_cost_cap() -> float:
    """Configured open-cost cap. A larger ladder rung cannot raise it."""
    configured = float(S.limits.get("max_open_cost_usd") or 0)
    if LADDER is None:
        return configured
    proposed = float(LADDER.open_cost_limit(configured))
    if proposed > configured:
        return configured
    return proposed


def current_stake() -> float:
    """Stake for the next entry: the ladder's when enabled, else the fixed size_usd.

    The stake is also clamped to the open-cost cap. The cap itself is not raised.
    """
    if LADDER is None:
        return float(TC["size_usd"])
    decision = LADDER.refresh(_ladder_mode())
    stake = float(decision["stake_usd"])
    cap = open_cost_cap()
    clamped = bool(cap > 0 and stake > cap)
    if clamped:
        stake = cap
    signature = (
        decision.get("state"), float(decision["stake_usd"]), stake, clamped,
        int(decision.get("unknown_excluded") or 0),
    )
    last = (
        _ladder_last.get("state"), _ladder_last.get("stake"),
        _ladder_last.get("applied"), _ladder_last.get("clamp"),
        _ladder_last.get("unknown"),
    )
    decision["applied_stake_usd"] = stake
    decision["clamped_to_open_cost"] = clamped
    decision["max_open_cost_usd"] = cap
    if signature != last:
        _ladder_last.update(
            state=decision.get("state"), stake=float(decision["stake_usd"]),
            applied=stake, clamp=clamped, unknown=int(decision.get("unknown_excluded") or 0),
        )
        jlog("events.jsonl", {"type": "ladder", **decision})
    return stake


GAMMA = "https://gamma-api.polymarket.com/events?slug="
CLOB_BOOK = "https://clob.polymarket.com/book?token_id="
CLOB_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
RTDS_WS = "wss://ws-live-data.polymarket.com"
RTDS_SUB = {"action": "subscribe", "subscriptions": [
    {"topic": "crypto_prices_chainlink", "type": "*", "filters": json.dumps({"symbol": "btc/usd"})},
    {"topic": "crypto_prices_twap_sixty", "type": "*", "filters": json.dumps({"symbol": "btc/usd"})}]}
WIN = 300
def la(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time(), TZ).isoformat(timespec="milliseconds")


def jlog(name, rec):
    rec = persist.redact_obj({"ts_la": la(), "ts": round(time.time(), 3), **rec}, S.secrets)
    path = os.path.join(LOG, name)
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(rec, default=str) + "\n")


class State:
    def __init__(self):
        self.spot = {}          # unix sec -> Chainlink spot
        self.twap = {}          # unix sec -> Chainlink TWAP60
        self.last_feed_wall = 0.0
        self.feed_source = "polybolt"
        self.feed_status = "starting"
        self.feed_creds = "no"
        self.markets = {}       # start -> market dict
        self.books = {}         # token -> {"bids":{p:s}, "asks":{p:s}, "t":wall}
        self.positions = []     # open paper trades
        self.entries = {}       # (start, side) -> count
        self.realized = 0.0
        self.n_trades = 0
        self.n_wins = 0
        self.sigma = None
        self.sigma_src = "none"
        self.last_eval = {}
        self.boot_sigma = None
        self.started = time.time()
        self.last_gap_logged = 0
        self.cb = {}            # unix sec -> last Coinbase BTC-USD trade (lag nowcast only)
        self.cb_last = None     # (wall_ts, price)
        self.spot_recv = {}
        self.twap_recv = {}
        self.secrets = []
        self.book = None
        self.engine = None
        self.mode = "paper"
        self.live_reason = "live_disabled"
        self.shutdown = False
        self.pending_submits = []
        self.submit_wake = None
        self.limits = {}
        # (window start, side, reasons) already written to logs/events/skips.jsonl
        self.skip_logged = {}


S = State()


# ---------------------------------------------------------------- Scout: price feed
def ingest(topic, pts):
    spot = topic in ("crypto_prices", "crypto_prices_chainlink")
    series = S.spot if spot else S.twap
    received = S.spot_recv if spot else S.twap_recv
    wall = time.time()
    for point in pts:
        try:
            sec = int(point["timestamp"]) // 1000
            if sec not in series:
                received[sec] = wall
            series[sec] = float(point["value"])
        except Exception:
            pass


def _all_secrets():
    return live_exec.secret_values(os.environ) + feed.secret_values(os.environ)


def _note_feed_tick(now_wall):
    if S.last_feed_wall and now_wall - S.last_feed_wall > TC["max_feed_lag_s"]:
        _taint_gap(S.last_feed_wall, now_wall)
    S.last_feed_wall = now_wall


def _on_polybolt(event):
    kind = event.get("kind")
    if kind == "authed":
        S.feed_status = "authenticated"
        return
    if kind == "subscribed":
        S.feed_status = "subscribed " + str(event.get("channel") or "")
        jlog("events.jsonl", {"type": "polybolt_subscribed", "channel": event.get("channel"),
                              "provider": event.get("provider")})
        return
    if kind == "error":
        S.feed_status = str(event.get("code") or "error")
        jlog("events.jsonl", {"type": "polybolt_error", "code": event.get("code"),
                              "channel": event.get("channel")})
        return
    if kind != "prices" or not event.get("points"):
        return
    now_wall = time.time()
    _note_feed_tick(now_wall)
    feed.apply_prices(S.spot, S.twap, S.spot_recv, S.twap_recv, event, now_wall)
    S.feed_status = "live"
    if event.get("seq_gap") or (event.get("dropped") or 0) > 0:
        jlog("events.jsonl", {"type": "polybolt_drop", "channel": event.get("channel"),
                              "dropped": event.get("dropped"), "seq_gap": bool(event.get("seq_gap"))})


async def _sleep_interruptible(seconds):
    remaining = float(seconds)
    while remaining > 0 and not S.shutdown:
        step = min(0.5, remaining)
        await asyncio.sleep(step)
        remaining -= step


async def polybolt_loop():
    """Chainlink BTC/USD spot and TWAP60 from PolyBolt. No text PING. One subscribe per connection."""
    rng = random.Random()
    attempt = 0
    missing_logged = False
    while not S.shutdown:
        persist.load_env_file(os.path.join(HERE, ".env"))
        S.secrets = _all_secrets()
        report = feed.credential_report(os.environ)
        S.feed_creds = report["present"]
        creds = feed.credentials(os.environ)
        if creds is None:
            S.feed_status = feed.credential_status(report)
            if not missing_logged:
                jlog("events.jsonl", {"type": "polybolt_credentials_missing",
                                      "missing": report["missing"], "invalid": report["bad_shape"]})
                missing_logged = True
            await _sleep_interruptible(30)
            continue
        missing_logged = False
        S.feed_status = "connecting"
        result = {"kind": "transient", "status": "disconnected", "close_code": None, "http_status": None, "retry_after": None}
        try:
            async with websockets.connect(feed.POLYBOLT_WS, open_timeout=10, ping_interval=None, max_size=2**22) as ws:
                jlog("events.jsonl", {"type": "polybolt_connected"})
                S.feed_status = "connected"
                attempt = 0
                result = await feed.run_connection(ws, creds, _on_polybolt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = feed.disconnect_result(exc)
        status = str(result.get("status") or "disconnected")
        S.feed_status = status
        jlog("events.jsonl", {"type": "polybolt_disconnected", "status": status,
                              "close_code": result.get("close_code"), "http_status": result.get("http_status")})
        if S.shutdown:
            break
        delay = feed.reconnect_delay(result.get("kind") or "transient", attempt, rng, result.get("retry_after"))
        attempt += 1
        await _sleep_interruptible(delay)


async def price_loop():
    if S.feed_source == "rtds":
        await rtds_loop()
        return
    if S.feed_source == "polybolt":
        await polybolt_loop()
        return
    S.feed_status = "feed.source must be polybolt or rtds"
    jlog("events.jsonl", {"type": "feed_source_invalid", "source": S.feed_source})
    while not S.shutdown:
        await _sleep_interruptible(30)


async def rtds_loop():
    while True:
        try:
            async with websockets.connect(RTDS_WS, open_timeout=10, ping_interval=20, max_size=2**22) as ws:
                jlog("events.jsonl", {"type": "rtds_connected"})
                async def poller():
                    while True:
                        await ws.send(json.dumps(RTDS_SUB))
                        await asyncio.sleep(SC["poll_interval_s"])
                pt = asyncio.create_task(poller())
                try:
                    while True:
                        m = await asyncio.wait_for(ws.recv(), 15)
                        if not m or m[0] != "{":
                            continue
                        d = json.loads(m)
                        topic, p = d.get("topic"), d.get("payload") or {}
                        if topic not in ("crypto_prices", "crypto_prices_chainlink", "crypto_prices_twap_sixty"):
                            continue
                        now_wall = time.time()
                        if "data" in p:
                            ingest(topic, p["data"])
                        elif "value" in p:
                            ingest(topic, [p])
                        _note_feed_tick(now_wall)
                finally:
                    pt.cancel()
        except Exception as e:
            jlog("events.jsonl", {"type": "rtds_error", "err": repr(e)[:200]})
            await asyncio.sleep(2)


async def coinbase_loop():
    """Public Coinbase ticker. Used ONLY to nowcast the 1-4 s by which the Chainlink
    snapshot lags real time: S_now = CL_spot(ts) * CB(now)/CB(ts). Settlement still uses Chainlink."""
    while True:
        try:
            async with websockets.connect("wss://ws-feed.exchange.coinbase.com", open_timeout=10, ping_interval=20) as ws:
                await ws.send(json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker"]}))
                while True:
                    d = json.loads(await asyncio.wait_for(ws.recv(), 30))
                    if d.get("type") == "ticker" and d.get("price"):
                        p, now = float(d["price"]), time.time()
                        S.cb[int(now)] = p; S.cb_last = (now, p)
        except Exception as e:
            jlog("events.jsonl", {"type": "coinbase_error", "err": repr(e)[:200]})
            await asyncio.sleep(3)


def nowcast(ts, spot):
    """Return (spot_now, t_eff, used_nowcast)."""
    if not SC.get("nowcast", True) or not S.cb_last or time.time() - S.cb_last[0] > 5:
        return spot, ts, False
    ref = None
    for k in range(0, 4):
        ref = S.cb.get(ts - k) or ref
        if ref: break
    if not ref:
        return spot, ts, False
    r = S.cb_last[1] / ref
    if abs(r - 1) > 0.01:      # implausible; ignore
        return spot, ts, False
    return spot * r, time.time(), True


def _taint_gap(start_wall, end_wall):
    first = int(start_wall) - int(start_wall) % WIN
    last = int(end_wall) - int(end_wall) % WIN
    for start in range(first, last + WIN, WIN):
        market = S.markets.get(start)
        if market is not None:
            market["feed_gap"] = True


def prune():
    cut = int(time.time()) - 3 * 3600
    for series in (S.spot, S.twap, S.cb, S.spot_recv, S.twap_recv):
        for key in [key for key in series if key < cut]:
            del series[key]


def latest(d):
    if not d:
        return None, None
    k = max(d)
    return k, d[k]


async def bootstrap_sigma(session):
    """Seed vol from Coinbase 1-min candles (public) until enough Chainlink history accrues."""
    try:
        async with session.get("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60",
                               timeout=aiohttp.ClientTimeout(total=10)) as r:
            c = await r.json()
        closes = [x[4] for x in sorted(c)[-120:]]
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
        S.boot_sigma = math.sqrt(sum(r * r for r in rets) / len(rets) / 60)
        jlog("events.jsonl", {"type": "sigma_bootstrap", "sigma_ann": model.sec_to_ann(S.boot_sigma), "n": len(rets)})
    except Exception as e:
        jlog("events.jsonl", {"type": "sigma_bootstrap_failed", "err": repr(e)[:200]})


def update_sigma():
    now = max(S.spot) if S.spot else int(time.time())
    step = SC["vol_return_step_s"]
    slow, ns = model.realized_sigma(S.spot, now, SC["vol_slow_window_s"], step)
    fast, nf = model.realized_sigma(S.spot, now, SC["vol_fast_window_s"], step)
    full_n = SC["vol_slow_window_s"] // step
    if slow is None and S.boot_sigma is None:
        S.sigma, S.sigma_src = None, "none"; return
    if slow is None:
        sig, src = S.boot_sigma, "coinbase_bootstrap"
    else:
        w = min(1.0, ns / full_n)
        base = slow if S.boot_sigma is None else math.sqrt(w * slow**2 + (1 - w) * S.boot_sigma**2)
        sig = math.sqrt(0.5 * base**2 + 0.5 * fast**2) if fast else base
        src = f"chainlink_rv(n={ns},w={w:.2f})"
    lo, hi = model.ann_to_sec(SC["vol_floor_ann"]), model.ann_to_sec(SC["vol_cap_ann"])
    S.sigma = min(hi, max(lo, sig)) * SC["vol_mult"]
    S.sigma_src = src


# ---------------------------------------------------------------- market discovery
def _id_list(value):
    """Decimal token ids from a list or from a JSON-encoded array string."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, (list, tuple)):
        return None
    ids = []
    for item in value:
        text = str(item).strip()
        if not text.isdecimal():
            return None
        ids.append(text)
    return ids


def outcome_token_ids(market: dict, version) -> tuple[str | None, str | None]:
    """Up and Down trading ids.

    Protocol V2 orders, books, and subscriptions use `positionIds`. V1 uses
    `clobTokenIds`. The migration guide says to choose by `version` even when
    both fields are present. On the BTC 5-minute markets fetched 2026-12-04
    the two lists were equal; a later split still follows `positionIds`.
    """
    outcomes = market.get("outcomes")
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except json.JSONDecodeError:
            return None, None
    if not isinstance(outcomes, list):
        return None, None
    try:
        up_at = outcomes.index("Up")
        down_at = outcomes.index("Down")
    except ValueError:
        return None, None
    kind = "v1" if version in (None, "") else str(version).strip().lower()
    raw = market.get("positionIds") if kind == "v2" else market.get("clobTokenIds")
    ids = _id_list(raw)
    if not ids or up_at >= len(ids) or down_at >= len(ids) or ids[up_at] == ids[down_at]:
        return None, None
    return ids[up_at], ids[down_at]


def market_from_gamma(event: dict, start: int) -> dict:
    """One discovered window. The fee rate is feeSchedule.rate, not takerBaseFee."""
    market = event["markets"][0]
    version = market.get("version") or event.get("version")
    up, down = outcome_token_ids(market, version)
    schedule = market.get("feeSchedule") or {}
    if market.get("feesEnabled", True):
        rate = float(schedule.get("rate", TC["fee_rate_default"]))
    else:
        rate = 0.0
    return {
        "start": int(start), "end": int(start) + WIN, "slug": event["slug"], "title": event.get("title"),
        "up": up, "down": down, "fee_rate": rate, "fee_exp": float(schedule.get("exponent", 1)),
        "meta": event.get("eventMetadata") or {}, "closed": market.get("closed"),
        "outcomePrices": market.get("outcomePrices"), "accepting": market.get("acceptingOrders"),
        "tick": market.get("orderPriceMinTickSize"), "min_order_size": market.get("orderMinSize"),
        "condition_id": market.get("conditionId"), "version": version,
        "resolution_source": market.get("resolutionSource") or event.get("resolutionSource"),
        "crypto_config": market.get("cryptoMarketConfig") or {}, "neg_risk": market.get("negRisk"),
    }


async def fetch_event(session, start):
    async with session.get(GAMMA + f"btc-updown-5m-{start}", timeout=aiohttp.ClientTimeout(total=10)) as r:
        evs = await r.json()
    if not evs:
        return None
    return market_from_gamma(evs[0], start)


async def discovery_loop(session):
    while True:
        now = int(time.time()); cur = now - now % WIN
        for st in (cur, cur + WIN):
            mk = S.markets.get(st)
            try:
                ev = await fetch_event(session, st)
            except Exception as exc:
                jlog("events.jsonl", {"type": "gamma_error", "start": st, "err": repr(exc)[:200]})
                continue
            if not ev:
                continue
            if mk is None:
                ev["ptb"] = None
                ev["ptb_src"] = None
                ev["ptb_fresh"] = False
                ev["ptb_locked"] = False
                S.markets[st] = ev
                jlog("events.jsonl", {"type": "market_discovered", "slug": ev["slug"], "fee_rate": ev["fee_rate"],
                                      "tick": ev.get("tick"), "min_order_size": ev.get("min_order_size"),
                                      "version": ev.get("version")})
            else:
                for key in ("meta", "closed", "outcomePrices", "accepting", "tick", "min_order_size",
                            "fee_rate", "fee_exp", "resolution_source", "crypto_config", "version", "condition_id"):
                    if ev.get(key) is not None:
                        mk[key] = ev[key]
        open_starts = set()
        if S.book is not None:
            open_starts = {int(item["start"]) for item in S.book.positions if item.get("start") is not None}
            open_starts.update(int(item["start"]) for item in S.book.intents
                               if item.get("start") is not None and item.get("status") not in {"not_sent", "rejected", "absent", "unmatched", "expired"})
        for st in [key for key in S.markets if key < cur - 3600 and key not in open_starts]:
            del S.markets[st]
        await asyncio.sleep(5)


def price_to_beat(mk):
    if mk.get("ptb_locked") and mk.get("ptb") is not None:
        return mk["ptb"]
    st = mk["start"]
    locked = feed.lock_price_to_beat(S.twap, S.twap_recv, st, TC["max_feed_lag_s"], S.feed_source)
    if locked:
        mk["ptb"] = locked["ptb"]
        mk["ptb_src"] = locked["src"]
        mk["ptb_fresh"] = locked["fresh"]
        mk["ptb_locked"] = True
        jlog("events.jsonl", {"type": "price_to_beat", "slug": mk["slug"], "ptb": mk["ptb"], "src": mk["ptb_src"], "fresh": locked["fresh"]})
    elif time.time() >= mk["end"] and (mk.get("meta") or {}).get("priceToBeat"):
        mk["ptb"] = float(mk["meta"]["priceToBeat"])
        mk["ptb_src"] = "gamma_priceToBeat"
        mk["ptb_fresh"] = False
        mk["ptb_locked"] = True
        jlog("events.jsonl", {"type": "price_to_beat", "slug": mk["slug"], "ptb": mk["ptb"], "src": mk["ptb_src"], "fresh": False})
    return mk.get("ptb")


# ---------------------------------------------------------------- books
def _num(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def apply_book(tok, bids, asks, meta=None):
    meta = meta or {}
    prev = S.books.get(tok) or {}
    exch = _num(meta.get("timestamp"))
    if exch and exch > 10**12:
        exch = exch / 1000.0
    tick = _num(meta.get("tick_size"))
    if tick is None:
        tick = prev.get("tick")
    minimum = _num(meta.get("min_order_size"))
    if minimum is None:
        minimum = prev.get("min_order_size")
    S.books[tok] = {
        "bids": {float(x["price"]): float(x["size"]) for x in bids},
        "asks": {float(x["price"]): float(x["size"]) for x in asks},
        "t": time.time(),
        "exch_ts": exch if exch is not None else prev.get("exch_ts"),
        "tick": tick,
        "min_order_size": minimum,
        "neg_risk": meta.get("neg_risk", prev.get("neg_risk")),
    }


async def book_ws_loop():
    while True:
        now = int(time.time()); cur = now - now % WIN
        toks = [t for st in (cur, cur + WIN) if st in S.markets for t in (S.markets[st]["up"], S.markets[st]["down"])]
        if not toks:
            await asyncio.sleep(1); continue
        try:
            async with websockets.connect(CLOB_WS, open_timeout=10, ping_interval=None, max_size=2**23) as ws:
                await ws.send(json.dumps({"assets_ids": toks, "type": "market"}))
                async def hb():
                    while True:
                        await asyncio.sleep(10); await ws.send("PING")
                h = asyncio.create_task(hb())
                deadline = cur + WIN + 1   # resubscribe after each rollover
                try:
                    while time.time() < deadline:
                        try:
                            m = await asyncio.wait_for(ws.recv(), max(0.5, deadline - time.time()))
                        except asyncio.TimeoutError:
                            break
                        if not m or m in ("PONG", "pong") or m[0] not in "[{":
                            continue
                        d = json.loads(m)
                        for ev in (d if isinstance(d, list) else [d]):
                            et = ev.get("event_type")
                            if et == "book":
                                apply_book(ev["asset_id"], ev.get("bids", []), ev.get("asks", []), ev)
                            elif et == "price_change":
                                for pc in ev.get("price_changes", []):
                                    book = S.books.get(pc["asset_id"])
                                    if not book:
                                        continue
                                    side = book["bids"] if pc["side"] == "BUY" else book["asks"]
                                    price, size = float(pc["price"]), float(pc["size"])
                                    if size == 0:
                                        side.pop(price, None)
                                    else:
                                        side[price] = size
                                    book["t"] = book["exch_ts"] = time.time()
                        trader_eval()
                finally:
                    h.cancel()
        except Exception as e:
            jlog("events.jsonl", {"type": "book_ws_error", "err": repr(e)[:200]})
            await asyncio.sleep(2)


# How often book_rest_loop wakes. One second is enough to REST-resync a book
# within about a second of crossing book_resync_s, without polling the CLOB
# on every tick. Requests stay gated by book_resync_s.
BOOK_REST_POLL_S = 1.0


async def book_rest_loop(session):
    """REST-resync books that are at least book_resync_s old.

    Wakes every BOOK_REST_POLL_S (1s) so a quiet book is fetched within about
    a second of crossing that threshold. Each token is requested at most about
    once per book_resync_s, and only when its book is missing or at least that
    old. Covers the current window's Up and Down tokens and the next window's
    tokens once that window is in S.markets (the same set the market websocket
    subscribes). The current window's clob-markets refresh stays on its 30s
    timer. The book request timeout stays 5s. Failures log book_rest_error.
    """
    attempted = {}
    while True:
        second = int(time.time())
        cur = second - second % WIN
        resync_s = float(TC["book_resync_s"])
        tokens = []
        for start in (cur, cur + WIN):
            market = S.markets.get(start)
            if not market:
                continue
            for tok in (market["up"], market["down"]):
                if tok and tok not in tokens:
                    tokens.append(tok)
        for tok in tokens:
            now = time.time()
            book = S.books.get(tok)
            stamp = book.get("t") if book else None
            if stamp is not None and now - stamp < resync_s:
                continue
            if now - attempted.get(tok, 0.0) < resync_s:
                continue
            attempted[tok] = now
            try:
                async with session.get(CLOB_BOOK + tok, timeout=aiohttp.ClientTimeout(total=5)) as response:
                    payload = await response.json()
                if "asks" in payload:
                    apply_book(tok, payload.get("bids", []), payload.get("asks", []), payload)
            except Exception as exc:
                jlog("events.jsonl", {"type": "book_rest_error", "err": repr(exc)[:200]})
        mk = S.markets.get(cur)
        if mk and mk.get("condition_id") and time.time() - mk.get("_clob_at", 0) > 30:
            mk["_clob_at"] = time.time()
            try:
                async with session.get("https://clob.polymarket.com/clob-markets/" + mk["condition_id"],
                                       timeout=aiohttp.ClientTimeout(total=5)) as response:
                    info = await response.json(content_type=None)
                fee = (info or {}).get("fd") or {}
                mk["clob_tick"] = info.get("mts")
                mk["clob_min_size"] = info.get("mos")
                # fd.r is the schedule rate. tbf, mbf, and base_fee stay unused.
                if gates.fee_rates_conflict(mk.get("fee_rate"), mk.get("fee_exp"), fee):
                    mk["fee_conflict"] = True
                    jlog("events.jsonl", {"type": "anomaly", "kind": "fee_conflict", "slug": mk["slug"],
                                          "gamma": mk.get("fee_rate"), "clob": fee.get("r"),
                                          "gamma_exp": mk.get("fee_exp"), "clob_exp": fee.get("e")})
                else:
                    mk["fee_conflict"] = False
                mk["taker_delay"] = bool(info.get("itode"))
            except Exception as exc:
                jlog("events.jsonl", {"type": "clob_market_error", "err": repr(exc)[:200]})
        await asyncio.sleep(BOOK_REST_POLL_S)


# ---------------------------------------------------------------- Trader (paper)
def compute_fair(mk):
    K = price_to_beat(mk)
    ts, spot = latest(S.spot)
    tt, tw = latest(S.twap)
    if K is None or ts is None or S.sigma is None:
        return None
    s_now, t_eff, nc = nowcast(ts, spot)
    tau = mk["end"] - t_eff
    twap_now = tw if (tt is not None and abs(tt - ts) <= 2) else None
    # the TWAP-anchor branch works on whole seconds of observed Chainlink data; nowcast feeds S only
    if twap_now is not None and mk["end"] - ts < 60:
        # anchor on official TWAP60 at data second ts; future spot path starts from nowcast S
        p, meth = model.fair_p_up(K, s_now, mk["end"] - ts, S.sigma, twap_now, S.spot, ts, SC["prob_clip"])
    else:
        p, meth = model.fair_p_up(K, s_now, tau, S.sigma, None, None, None, SC["prob_clip"])
    return {"K": K, "spot": spot, "spot_now": s_now, "nowcast": nc, "cb": S.cb_last[1] if S.cb_last else None,
            "twap": tw, "data_ts": ts, "tau": round(tau, 2), "p_up": p, "method": meth + ("+nowcast" if nc else "")}


def _sync():
    if S.book is None:
        return
    S.positions = list(S.book.positions)
    S.realized = S.book.realized
    S.n_trades = S.book.n_trades
    S.n_wins = S.book.n_wins


def _venue_tick(market, book):
    return gates.effective_tick((book or {}).get("tick"), market.get("tick"), market.get("clob_tick"))


def _venue_min(market, book):
    return gates.strictest_min_size((book or {}).get("min_order_size"), market.get("min_order_size"), market.get("clob_min_size"))


# Skip reasons worth a signals.jsonl / skips.jsonl line. price_floor is the ask floor.
# market_rules:<check> is logged too, including market_rules:version.
SIGNAL_SKIP_REASONS = (
    "insufficient_depth",
    "opposite_side",
    "edge",
    "price_cap",
    "price_floor",
    "feed_stale",
    "ptb_stale",
    "book_stale",
    "insufficient_balance",
)


def skip_worth_logging(reasons) -> bool:
    for reason in reasons or []:
        text = str(reason)
        if text in SIGNAL_SKIP_REASONS or text.startswith("market_rules"):
            return True
    return False


def should_open_readonly_reconcile(limits: dict, environ: dict) -> bool:
    """Paper may query the CLOB when a key and wallet exist and no proxy is set.

    The lookup never posts. Missing credentials use the time-based expiry instead.
    A ready live config connects on its own path, so this stays false there.
    """
    if limits.get("ready"):
        return False
    key = str(environ.get("POLYMARKET_PRIVATE_KEY") or "")
    wallet = str(environ.get("POLYMARKET_WALLET_ADDRESS") or "")
    if not key or not wallet:
        return False
    if gates.proxy_env_set(environ):
        return False
    return True


def _log_released(items) -> None:
    for item in items or []:
        jlog("events.jsonl", {
            "type": "reservation_released",
            "id": item.get("id"),
            "slug": item.get("slug"),
            "side": item.get("side"),
            "status": item.get("status"),
            "reason": item.get("reason"),
            "stake_usd": item.get("stake_usd"),
        })


def _log_fill_quality(notes) -> None:
    for item in notes or []:
        jlog("trades.jsonl", _live_attempt_log("live_fill_quality", item.get("id"), {
            "status": item.get("status"),
            "reason": item.get("reason"),
            "order_id": item.get("order_id"),
            "slug": item.get("slug"),
            "side": item.get("side"),
            "fill_quality": item.get("fill_quality"),
            "latency": item.get("latency"),
        }))


_last_eval_t = 0.0
def trader_eval(force=False):
    global _last_eval_t
    now = time.time()
    if not force and now - _last_eval_t < 0.25:
        return
    _last_eval_t = now
    if S.book is None:
        return
    cur = int(now) - int(now) % WIN
    mk = S.markets.get(cur)
    if not mk:
        return
    fair = compute_fair(mk)
    if not fair:
        S.last_eval = {"slug": mk["slug"], "status": "waiting (price-to-beat/sigma/feed)"}
        return
    secs_left, elapsed = mk["end"] - now, now - mk["start"]
    feed_fresh = gates.point_is_fresh(fair["data_ts"], S.spot_recv.get(fair["data_ts"]), now, TC["max_feed_lag_s"])
    feed_gap = bool(mk.get("feed_gap")) or gates.window_has_feed_gap(
        S.spot.keys(), mk["start"], int(now), TC["max_feed_lag_s"])
    rules_ok, rules_reason = gates.market_rules_ok(mk)
    if mk.get("fee_conflict"):
        rules_ok = False
        if rules_reason == "ok":
            rules_reason = "fee_conflict"
    live_requested = bool(S.limits.get("requested"))
    attempts = int(S.limits.get("max_attempts") or 2)
    ev = {"slug": mk["slug"], "start": mk["start"], "end": mk["end"], "secs_left": round(secs_left, 1), **fair,
          "feed_lag": round(now - fair["data_ts"], 2), "sigma_ann": model.sec_to_ann(S.sigma), "sides": {},
          "mode": S.mode, "rules_ok": rules_ok}
    window_reasons = []
    # One band for both sides. Paper (record_paper) and live (begin_intent) share this gate.
    band = gates.trader_band(TC)
    stake = current_stake()
    for side, token, side_fair in (("Up", mk["up"], fair["p_up"]), ("Down", mk["down"], 1 - fair["p_up"])):
        book = S.books.get(token) or {}
        asks = sorted((book.get("asks") or {}).items())
        exch_age = (now - book["exch_ts"]) if book.get("exch_ts") else None
        block = S.book.entry_block(cur, side, 1 if not live_requested else attempts)
        occupied = side if block == "already_entered" else ("Down" if side == "Up" else "Up") if block == "opposite_side" else None
        balance = getattr(S.engine, "balance_usd", None) if live_requested and S.engine is not None else None
        allowance = getattr(S.engine, "allowance_usd", None) if live_requested and S.engine is not None else None
        plan = gates.evaluate_entry(
            fair=side_fair, asks=asks, fee_rate=mk["fee_rate"], fee_exp=mk["fee_exp"],
            max_price=band["max_price"], min_price=band["min_price"], edge_threshold=band["edge_threshold"],
            size_usd=stake,
            depth_cushion_mult=band["depth_cushion_mult"],
            limit_price_extra_ticks=band["limit_price_extra_ticks"],
            min_shares=TC["min_shares"], tick=_venue_tick(mk, book), min_order_size=_venue_min(mk, book),
            book_age_s=(now - book["t"]) if book.get("t") else None, book_exchange_age_s=exch_age,
            max_book_age_s=TC["max_book_age_s"], feed_fresh=feed_fresh, ptb_fresh=bool(mk.get("ptb_fresh")),
            feed_gap=feed_gap, secs_left=secs_left, min_secs_left=TC["min_secs_left"], elapsed=elapsed,
            min_secs_elapsed=TC["min_secs_elapsed"], side=side, occupied_side=occupied,
            kill=S.book.kill_latched(S.limits.get("kill_env", False)), rules_ok=rules_ok,
            rules_reason=rules_reason, accepting=mk.get("accepting"),
            live=live_requested, live_entry_allowed=bool(S.engine and S.engine.entry_allowed),
            open_cost_usd=S.book.open_cost(), reserved_usd=S.book.reserved_cost(),
            max_open_cost_usd=open_cost_cap(),
            balance_usd=balance, allowance_usd=allowance,
        )
        ev["sides"][side] = {
            "fair": side_fair, "ask": plan["best_ask"], "ask_size": plan["best_ask_size"], "bid": max(book["bids"]) if book.get("bids") else None,
            "fee_ps": plan["fee_per_share"], "edge": plan["edge"], "book_age": round(now - book["t"], 1) if book.get("t") else None,
            "status": plan["action"] if plan["action"] == "enter" else ",".join(plan["reasons"]),
        }
        sig = {"type": "signal", "slug": mk["slug"], "side": side, "best_ask": plan["best_ask"],
               "fee_per_share": None if plan["fee_per_share"] is None else round(plan["fee_per_share"], 5),
               "fair_prob": round(side_fair, 4), "edge": None if plan["edge"] is None else round(plan["edge"], 4),
               "fillable_shares": round(plan["shares"], 4), "fillable_usd": round(plan["cost_usd"], 4),
               "secs_left": round(secs_left, 1), "feed_lag": round(now - fair["data_ts"], 2),
               "spot": fair["spot"], "twap": fair["twap"], "price_to_beat": fair["K"], "method": fair["method"],
               "sigma_ann": round(model.sec_to_ann(S.sigma), 3), "blocked": plan["reasons"], "rules": rules_reason,
               "stake_usd": stake}
        if plan["action"] != "enter":
            key = (cur, side, tuple(plan["reasons"]))
            notable = skip_worth_logging(plan["reasons"])
            if notable and S.last_eval.get("_sigkey") != key:
                jlog("signals.jsonl", sig)
                S.last_eval["_sigkey"] = key
            if notable and S.skip_logged.get(side) != key:
                skip = skip_report.record(
                    mk["slug"], side, plan, band["min_price"], band["max_price"],
                )
                skip["stake_usd"] = stake
                jlog(skip_report.RELATIVE_LOG, skip)
                S.skip_logged[side] = key
            if LADDER is not None:
                blocked_rung = [item for item in plan["reasons"] if item in ("insufficient_depth", "exposure_cap")]
                rung_key = (cur, side, tuple(blocked_rung), stake)
                if blocked_rung and S.skip_logged.get(("ladder", side)) != rung_key:
                    S.skip_logged[("ladder", side)] = rung_key
                    jlog("events.jsonl", {
                        "type": "ladder", "event": "skip", "slug": mk["slug"], "side": side,
                        "stake_usd": stake, "reasons": blocked_rung, "max_open_cost_usd": open_cost_cap(),
                    })
            window_reasons.extend(plan["reasons"])
            continue
        jlog("signals.jsonl", sig)
        if live_requested:
            created_wall = time.time()
            intent = S.book.begin_intent({
                "slug": mk["slug"], "start": cur, "end": mk["end"], "side": side, "token_id": token,
                "condition_id": mk.get("condition_id"), "stake_usd": stake, "limit_price": plan["limit_price"],
                "fee_rate": mk["fee_rate"], "fee_exp": mk["fee_exp"], "fair_prob": round(side_fair, 4),
                "edge": round(plan["net_edge"], 4), "price_to_beat": fair["K"], "secs_left": round(secs_left, 1),
                "sigma_ann": round(model.sec_to_ann(S.sigma), 3), "entry_time_la": la(now),
                "planned_shares": plan["shares"], "planned_vwap": plan["vwap"],
                "planned_cost_usd": plan["cost_usd"], "planned_best_ask": plan["best_ask"],
                "planned_limit_price": plan["limit_price"],
                "planned_edge": None if plan["net_edge"] is None else round(plan["net_edge"], 6),
                "order_type": live_exec.normalize_order_type(S.limits.get("order_type")),
                "depth_cushion_mult": band["depth_cushion_mult"],
                "latency": {
                    "book_age_ms": live_exec.age_ms(created_wall, book.get("t")),
                    "feed_age_ms": live_exec.age_ms(created_wall, fair.get("data_ts")),
                },
            }, attempts)
            if intent:
                queue_pending_submit(intent["id"])
                jlog("trades.jsonl", {
                    "type": "live_intent", "id": intent["id"], "slug": mk["slug"], "side": side,
                    "limit_price": plan["limit_price"], "stake_usd": stake,
                    "planned_shares": intent.get("planned_shares"),
                    "planned_vwap": intent.get("planned_vwap"),
                    "planned_cost_usd": intent.get("planned_cost_usd"),
                    "planned_best_ask": intent.get("planned_best_ask"),
                    "planned_limit_price": intent.get("planned_limit_price"),
                    "planned_edge": intent.get("planned_edge"),
                    "order_type": intent.get("order_type"),
                    "depth_cushion_mult": intent.get("depth_cushion_mult"),
                })
            continue
        shares = plan["shares"]
        pos = {"slug": mk["slug"], "start": cur, "end": mk["end"], "side": side, "shares": round(shares, 4),
               "ask_vwap": round(plan["vwap"], 4), "best_ask": plan["best_ask"], "cost_usd": round(plan["cost_usd"], 4),
               "fee_usd": round(plan["fee_usd"], 5), "fee_per_share": round(plan["fee_usd"] / shares, 5),
               "fair_prob": round(side_fair, 4), "edge": round(plan["net_edge"], 4), "price_to_beat": fair["K"],
               "entry_ts": now, "entry_time_la": la(now), "secs_left_at_entry": round(secs_left, 1),
               "sigma_ann": round(model.sec_to_ann(S.sigma), 3), "partial": False, "stake_usd": stake}
        pos = S.book.record_paper(pos)
        _sync()
        left = shares
        for price, size in list(book.get("asks", {}).items()):
            if left <= 0:
                break
            take = min(size, left)
            book["asks"][price] = size - take
            left -= take
            if book["asks"][price] <= 1e-9:
                book["asks"].pop(price, None)
        jlog("trades.jsonl", {"type": "paper_entry", **pos})
    ev["blocked"] = sorted(set(window_reasons))
    S.last_eval = {**ev, "_sigkey": S.last_eval.get("_sigkey")}


def _gamma_backoff(age_s: float) -> float:
    return 15 if age_s < 1800 else 60


# ---------------------------------------------------------------- settlement
async def settle_loop(session):
    while not S.shutdown:
        now = time.time()
        for mk in list(S.markets.values()):
            if mk["end"] > now or mk.get("feed_noted"):
                continue
            if mk["end"] in S.twap:
                mk["feed_final"] = S.twap[mk["end"]]
                anchor = mk.get("ptb")
                mk["feed_outcome"] = None if anchor is None else ("Up" if mk["feed_final"] >= anchor else "Down")
                mk["feed_noted"] = True
                jlog("events.jsonl", {"type": "window_feed_observation", "slug": mk["slug"], "ptb": anchor,
                                      "final": mk["feed_final"], "outcome": mk["feed_outcome"],
                                      "note": "provisional Chainlink observation; not a settlement"})
            elif now - mk["end"] > 30 and not mk.get("gap_logged"):
                mk["gap_logged"] = True
                jlog("events.jsonl", {"type": "anomaly", "kind": "no_twap_at_end", "slug": mk["slug"]})
        if S.book is not None:
            for pos in list(S.book.positions):
                end = pos.get("end")
                start = pos.get("start")
                if end is None or end > now or now - end < 20 or start is None:
                    continue
                mk = S.markets.get(start)
                if mk and now - mk.get("_last_gamma", 0) < _gamma_backoff(now - end):
                    continue
                if mk:
                    mk["_last_gamma"] = now
                try:
                    ev = await fetch_event(session, int(start))
                except Exception as exc:
                    jlog("events.jsonl", {"type": "gamma_error", "start": start, "err": repr(exc)[:200]})
                    continue
                if not ev:
                    continue
                if start not in S.markets:
                    ev["ptb"] = pos.get("price_to_beat")
                    ev["ptb_src"] = "restored"
                    ev["ptb_fresh"] = False
                    ev["ptb_locked"] = True
                    S.markets[start] = ev
                    mk = ev
                outcome, source = settlement.official_outcome(ev.get("closed"), ev.get("outcomePrices"), ev.get("meta"))
                meta = ev.get("meta") or {}
                if outcome is None:
                    if source == "official_conflict" and not (mk or {}).get("_conflict_logged"):
                        if mk is not None:
                            mk["_conflict_logged"] = True
                        jlog("events.jsonl", {"type": "anomaly", "kind": "official_conflict", "slug": pos.get("slug")})
                    continue
                feed_outcome = (mk or {}).get("feed_outcome")
                if feed_outcome and feed_outcome != outcome:
                    jlog("events.jsonl", {"type": "anomaly", "kind": "settle_mismatch", "slug": pos.get("slug"),
                                          "feed": feed_outcome, "official": outcome})
                official_ptb = meta.get("priceToBeat")
                if official_ptb and pos.get("price_to_beat") and abs(float(official_ptb) - float(pos["price_to_beat"])) > 0.01:
                    jlog("events.jsonl", {"type": "anomaly", "kind": "ptb_mismatch", "slug": pos.get("slug"),
                                          "ours": pos.get("price_to_beat"), "official": official_ptb})
                row = S.book.settle_official(pos, outcome, meta.get("finalPrice"), source, la())
                if row is None:
                    continue
                kind = "live_settle" if pos.get("mode") == "live" else "paper_settle"
                jlog("trades.jsonl", {"type": kind, **row})
                jlog("events.jsonl", {"type": "window_final", "slug": pos.get("slug"), "outcome": outcome, "src": source,
                                      "official_final": meta.get("finalPrice"), "official_ptb": official_ptb})
                S.book.flush_csv(os.path.join(LOG, "trades.csv"))
                _sync()
        await asyncio.sleep(1)


# ---------------------------------------------------------------- housekeeping / status
async def housekeeping():
    last_tick = 0
    while not S.shutdown:
        try:
            now = time.time()
            update_sigma(); prune(); trader_eval(force=True)
            if S.last_feed_wall and now - S.last_feed_wall > TC["max_feed_lag_s"]:
                _taint_gap(S.last_feed_wall, now)
            if S.last_feed_wall and now - S.last_feed_wall > 10 and now - S.last_gap_logged > 60:
                S.last_gap_logged = now
                jlog("events.jsonl", {"type": "anomaly", "kind": "feed_gap", "secs": round(now - S.last_feed_wall, 1)})
            snapshot = S.last_eval
            if now - last_tick >= AC["tick_log_every_s"] and snapshot.get("sides"):
                last_tick = now
                jlog("ticks.jsonl", {k: snapshot.get(k) for k in ("slug", "secs_left", "K", "spot", "spot_now", "cb", "twap", "tau", "p_up",
                                                                  "method", "feed_lag", "sigma_ann", "sides", "blocked", "mode")})
            _sync()
            intents = []
            if S.book is not None:
                intents = [{"id": item.get("id"), "slug": item.get("slug"), "side": item.get("side"), "status": item.get("status"),
                            "shares": item.get("shares"), "cost_usd": item.get("cost_usd"), "order_id": item.get("order_id")}
                           for item in S.book.intents if item.get("status") not in {"rejected", "absent", "unmatched", "not_sent", "expired"}]
            status = {"updated_la": la(), "updated_unix": round(now, 3), "uptime_s": int(now - S.started),
                      "eval": {k: v for k, v in snapshot.items() if k != "_sigkey"},
                      "sigma_src": S.sigma_src, "open_positions": S.positions, "realized_pnl": round(S.realized, 4),
                      "n_trades": S.n_trades, "n_wins": S.n_wins, "feed_age_s": round(now - S.last_feed_wall, 1) if S.last_feed_wall else None,
                      "feed_source": S.feed_source, "feed_status": S.feed_status, "feed_creds": S.feed_creds,
                      "markets": sorted(m["slug"] for m in S.markets.values()), "pid": os.getpid(), "mode": S.mode,
                      "live_reason": S.live_reason, "kill": bool(S.book and S.book.kill), "open_intents": intents,
                      "open_cost": round(S.book.open_cost(), 6) if S.book else 0.0,
                      "reserved_cost": round(S.book.reserved_cost(), 6) if S.book else 0.0,
                      "max_open_cost_usd": open_cost_cap(),
                      "ladder": LADDER.current if LADDER is not None else None}
            persist.atomic_write(os.path.join(LOG, "state.json"), status)
        except Exception as exc:
            try:
                jlog("events.jsonl", {"type": "housekeeping_error", "err": type(exc).__name__})
            except Exception:
                pass
        await asyncio.sleep(1)


EXECUTION_IDLE_S = 0.2


def pending_submit_event() -> asyncio.Event:
    if S.submit_wake is None:
        S.submit_wake = asyncio.Event()
    return S.submit_wake


def queue_pending_submit(intent_id: str) -> None:
    """Queue a live intent and wake execution_loop without waiting out the idle timeout."""
    S.pending_submits.append(intent_id)
    wake = S.submit_wake
    if wake is not None:
        wake.set()


async def execution_loop():
    last_sweep = 0.0
    wake = pending_submit_event()
    while not S.shutdown:
        if S.engine is not None and S.engine.broker is not None and S.limits.get("ready"):
            await S.engine.refresh_eligibility()
            S.live_reason = S.engine.block_reason
            S.mode = "live" if S.engine.entry_allowed else "live_blocked"
            await S.engine.refresh_balance()
        if S.pending_submits and S.engine is not None:
            intent_id = S.pending_submits.pop(0)
            result = await S.engine.submit(intent_id)
            _sync()
            jlog("trades.jsonl", _live_attempt_log("live_submit", intent_id, result))
            if result.get("status") == "submit_unknown":
                result = await S.engine.reconcile_after_unknown(intent_id, stopped=lambda: S.shutdown)
                _sync()
                jlog("trades.jsonl", _live_attempt_log("live_reconcile", intent_id, result))
                _log_fill_quality(getattr(S.engine, "last_quality_notes", None))
            continue
        now = time.time()
        if S.engine is not None and now - last_sweep >= 15:
            last_sweep = now
            released = await S.engine.sweep_ended(now)
            _log_released(released)
            _log_fill_quality(getattr(S.engine, "last_quality_notes", None))
            _sync()
        wake.clear()
        if S.pending_submits and S.engine is not None:
            continue
        try:
            await asyncio.wait_for(wake.wait(), timeout=EXECUTION_IDLE_S)
        except asyncio.TimeoutError:
            pass


def configure_runtime():
    persist.load_env_file(os.path.join(HERE, ".env"))
    S.secrets = _all_secrets()
    mode_summary = trade_store.migrate_log_dir(LOG)
    if mode_summary.get("csv_changed") or mode_summary.get("rebuilt") or mode_summary.get("unknown"):
        jlog("events.jsonl", {
            "type": "trade_mode",
            "event": "migration",
            "csv_changed": mode_summary.get("csv_changed"),
            "rebuilt": mode_summary.get("rebuilt"),
            "paper": mode_summary.get("paper"),
            "live": mode_summary.get("live"),
            "unknown": mode_summary.get("unknown"),
            "note": "rows with mode unknown are excluded from the ladder bankroll",
        })
    S.feed_source = feed.feed_source(CFG)
    report = feed.credential_report(os.environ)
    S.feed_creds = report["present"]
    if S.feed_source == "polybolt" and report["present"] != "yes":
        S.feed_status = feed.credential_status(report)
    elif S.feed_source == "invalid":
        S.feed_status = "feed.source must be polybolt or rtds"
    S.limits = live_exec.live_config(CFG, os.environ)
    S.book = live_exec.ExecutionBook(os.path.join(LOG, "execution_state.json"), os.path.join(LOG, "KILL"))
    if S.book.load():
        if trade_store.stamp_positions(LOG, S.book.positions):
            S.book.save()
        S.book.flush_csv(os.path.join(LOG, "trades.csv"))
    else:
        restored = settlement.restore_from_logs(LOG)
        S.book.positions = restored["positions"]
        S.book.realized = restored["realized"]
        S.book.n_trades = restored["n_trades"]
        S.book.n_wins = restored["n_wins"]
        trade_store.stamp_positions(LOG, S.book.positions)
        S.book.save()
    S.book.kill_latched(bool(S.limits.get("kill_env")))
    _sync()


async def _readonly_startup_reconcile() -> None:
    """Clean stuck intents without posting. Paper closes the client before trading starts."""
    if S.engine is None:
        return
    if not should_open_readonly_reconcile(S.limits, os.environ):
        _log_released(await S.engine.startup_cleanup(time.time(), cancel_resting=False))
        _log_fill_quality(getattr(S.engine, "last_quality_notes", None))
        return
    broker = live_exec.PolymarketBroker(os.environ)
    try:
        await broker.connect()
    except Exception as exc:
        jlog("events.jsonl", {"type": "reconcile_connect_failed", "err": type(exc).__name__})
        await broker.close()
        _log_released(await S.engine.startup_cleanup(time.time(), cancel_resting=False))
        _log_fill_quality(getattr(S.engine, "last_quality_notes", None))
        return
    S.engine.broker = broker
    try:
        released = await S.engine.startup_cleanup(time.time(), cancel_resting=False)
    finally:
        await broker.close()
        S.engine.broker = None
        S.engine.entry_allowed = False
    _log_released(released)
    _log_fill_quality(getattr(S.engine, "last_quality_notes", None))


async def _arm_live():
    if not S.limits.get("requested"):
        S.mode = "paper"
        S.live_reason = "live_disabled"
        S.engine = live_exec.Engine(S.book, None, S.limits)
        await _readonly_startup_reconcile()
        _sync()
        return None
    if not S.limits.get("ready"):
        S.mode = "live_blocked"
        S.live_reason = ",".join(S.limits.get("reasons") or ["not_ready"])
        S.engine = live_exec.Engine(S.book, None, S.limits)
        S.engine.entry_allowed = False
        S.engine.block_reason = S.live_reason
        await _readonly_startup_reconcile()
        _sync()
        return None
    broker = live_exec.PolymarketBroker(os.environ)
    S.engine = live_exec.Engine(S.book, broker, S.limits)
    try:
        await broker.connect()
    except Exception as exc:
        S.engine.entry_allowed = False
        S.engine.block_reason = "client_connect_failed"
        jlog("events.jsonl", {"type": "live_connect_failed", "err": type(exc).__name__})
    if S.book.kill:
        S.engine.entry_allowed = False
        S.engine.block_reason = "kill_switch"
    else:
        await S.engine.refresh_eligibility(force=True)
    S.mode = "live" if S.engine.entry_allowed else "live_blocked"
    S.live_reason = S.engine.block_reason
    released = await S.engine.startup_cleanup(time.time(), cancel_resting=True)
    _log_released(released)
    _log_fill_quality(getattr(S.engine, "last_quality_notes", None))
    if getattr(broker, "client", None) is not None:
        await S.engine.refresh_balance(force=True)
    _sync()
    return broker


async def _shutdown(broker):
    S.shutdown = True
    if S.submit_wake is not None:
        S.submit_wake.set()
    if broker is not None and S.engine is not None:
        try:
            await S.engine.cancel_resting()
        except Exception as exc:
            jlog("events.jsonl", {"type": "cancel_failed", "err": type(exc).__name__})
        await broker.close()
    if S.book is not None:
        S.book.save()


def _live_attempt_log(kind: str, intent_id, result: dict) -> dict:
    """One trades.jsonl line for a live intent's outcome.

    Existing keys stay. The planned-versus-actual fields sit beside them when
    the attempt has already filled, partially filled, or missed.
    """
    record = {
        "type": kind,
        "id": intent_id,
        "status": result.get("status"),
        "reason": result.get("reason"),
        "order_id": result.get("order_id"),
        "shares": result.get("shares"),
        "cost_usd": result.get("cost_usd"),
        "cost_basis": result.get("cost_basis"),
        "error_class": result.get("error_class"),
        "error_message": result.get("error_message"),
    }
    if result.get("slug"):
        record["slug"] = result.get("slug")
    if result.get("side"):
        record["side"] = result.get("side")
    quality = result.get("fill_quality") or {}
    if quality:
        record["fill_quality"] = quality
        for key in (
            "planned_shares", "planned_vwap", "planned_cost_usd", "planned_best_ask",
            "planned_limit_price", "planned_edge", "order_type", "depth_cushion_mult",
            "actual_shares", "actual_vwap", "actual_cost_usd", "price_slippage", "share_fill_ratio",
        ):
            record[key] = quality.get(key)
    latency = result.get("latency")
    lookup = getattr(S.book, "_intent", None) if S.book is not None else None
    if not isinstance(latency, dict) and callable(lookup) and intent_id:
        try:
            latency = lookup(intent_id).get("latency")
        except (KeyError, TypeError, AttributeError):
            latency = None
    record["latency"] = live_exec.copy_latency(latency or {})
    return record


async def main():
    validate_book_timing(TC)
    validate_trader_fill(TC)
    configure_runtime()
    broker = await _arm_live()
    jlog("events.jsonl", {
        "type": "start", "pid": os.getpid(), "mode": S.mode, "live_reason": S.live_reason,
        "config_live_enabled": bool((CFG.get("live") or {}).get("enabled", False)),
        "restored_open": len(S.positions), "kill": bool(S.book.kill),
        "feed_source": S.feed_source, "feed_creds": S.feed_creds,
        "max_open_cost_usd": (S.limits or {}).get("max_open_cost_usd"),
        "order_type": (S.limits or {}).get("order_type"),
        "submit_timeout_s": (S.limits or {}).get("submit_timeout_s"),
        "stake": current_stake(),
        "max_attempts_per_window": (S.limits or {}).get("max_attempts"),
        "open_cost": S.book.open_cost() if S.book else 0.0,
        "reserved_cost": S.book.reserved_cost() if S.book else 0.0,
    })
    async with aiohttp.ClientSession(trust_env=False, headers={"User-Agent": "polybtc/1.0"}) as session:
        await bootstrap_sigma(session)
        for pos in list(S.positions):
            if pos.get("start") in (None, "") or pos["start"] in S.markets:
                continue
            try:
                ev = await fetch_event(session, int(pos["start"]))
                if ev:
                    ev["ptb"] = pos.get("price_to_beat")
                    ev["ptb_src"] = "restored"
                    ev["ptb_fresh"] = False
                    ev["ptb_locked"] = True
                    S.markets[pos["start"]] = ev
            except Exception:
                pass
        tasks = [asyncio.create_task(coro) for coro in (
            price_loop(), coinbase_loop(), discovery_loop(session), book_ws_loop(), book_rest_loop(session),
            settle_loop(session), housekeeping(), execution_loop())]
        try:
            while not S.shutdown:
                await asyncio.sleep(0.2)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await _shutdown(broker)
            print("stopped; execution state saved", flush=True)
            if broker is not None:
                print("resting-order cancel was requested", flush=True)


def _plain_number(value) -> str:
    """Print a config number without rounding 0.065 to 0.07. At least two decimal places."""
    text = format(Decimal(str(value)).normalize(), "f")
    if "." not in text:
        return text + ".00"
    whole, frac = text.split(".", 1)
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    return whole + "." + frac


def format_check(cfg, environ, kill_exists: bool, env_file_exists: bool) -> tuple[int, str]:
    """Read local config only. No network, no orders, and no secret values."""
    limits = live_exec.live_config(cfg, environ)
    if not limits["requested"]:
        mode = "paper"
    elif limits["ready"] and not kill_exists:
        mode = "live_config_ready"
    else:
        mode = "live_blocked"
    source = feed.feed_source(cfg)
    report = feed.credential_report(environ)
    lines = [
        f"mode: {mode}",
        f"live.enabled: {str(bool((cfg.get('live') or {}).get('enabled', False))).lower()}",
        f"live.requested: {str(bool(limits['requested'])).lower()}",
        f"local_ready: {str(bool(limits['ready'])).lower()}",
        "reasons: " + (",".join(limits["reasons"]) if limits["reasons"] else "none"),
        "POLYBTC_LIVE_CONFIRM: " + ("YES" if str(environ.get("POLYBTC_LIVE_CONFIRM") or "") == live_exec.CONFIRM_VALUE else "not YES"),
        "POLYMARKET_PRIVATE_KEY: " + ("set" if environ.get("POLYMARKET_PRIVATE_KEY") else "missing"),
        "POLYMARKET_WALLET_ADDRESS: " + ("set" if environ.get("POLYMARKET_WALLET_ADDRESS") else "missing"),
        f"feed.source: {source}",
        f"feed.creds: {report['present']}",
        "feed.status: " + (feed.credential_status(report) if source == "polybolt" else (
            "legacy RTDS (public)" if source == "rtds" else "feed.source must be polybolt or rtds"
        )),
        "proxy_env: " + ("set" if gates.proxy_env_set(environ) else "unset"),
        "kill_file: " + ("present" if kill_exists else "absent"),
        "env_file: " + ("present" if env_file_exists else "absent"),
        "orders: not sent",
    ]
    band = gates.trader_band(cfg.get("trader") or {})
    lines.extend([
        f"min_price: {_plain_number(band['min_price'])}",
        f"max_price: {_plain_number(band['max_price'])}",
        f"edge_threshold: {_plain_number(band['edge_threshold'])}",
        f"depth_cushion_mult: {_plain_number(band['depth_cushion_mult'])}",
        f"limit_price_extra_ticks: {int(band['limit_price_extra_ticks'])}",
        f"order_type: {limits['order_type']}",
    ])
    lad = cfg.get("ladder") or {}
    if lad.get("enabled"):
        lset = ladder.settings(lad)
        hard = float(lset["max_stake_usd"])
        top = min(float(lset["rungs"][-1]), hard)
        lines.append(
            f"ladder: on, start ${lset['start_bankroll']:,.0f}, risk {lset['risk_pct']:.1%}, "
            f"stake ${lset['rungs'][0]:.0f}-${top:.0f}, max stake ${hard:.0f}, adapts on last {lset['window_trades']}"
        )
    else:
        fixed = float((cfg.get("trader") or {}).get("size_usd", 15))
        lines.append(f"ladder: off, fixed stake ${fixed:.0f}")
    if mode == "live_config_ready":
        lines.append("note: geoblock and closed-only are checked only while bot.py is running; this check did not contact the exchange")
    code = 1 if limits["requested"] and not limits["ready"] else 0
    if source == "invalid" or (source == "polybolt" and report["present"] != "yes"):
        code = 1
    return code, "\n".join(lines)


def write_kill_file(path) -> None:
    path = os.fspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("kill\n")


def clear_kill_file(path) -> bool:
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


async def cancel_all():
    configure_runtime()
    if not S.limits.get("ready"):
        print("Live mode is not configured. No order was sent and no cancel was sent.")
        return 2
    S.book.kill = True
    S.kill_path_written = S.book.kill_path.write_text("kill\n", encoding="utf-8")
    S.book.save()
    broker = await _arm_live()
    if broker is None:
        print("Live client was not created. No cancel was sent.")
        return 2
    result = await S.engine.cancel_resting()
    await S.engine.startup_cleanup(time.time(), cancel_resting=True)
    await broker.close()
    print("Cancel requested. New entries stay off until you run: python bot.py --clear-kill")
    print("canceled" if result.get("ok") else "cancel_failed")
    return 0 if result.get("ok") else 1


def _install_signals():
    def handle(*_args):
        S.shutdown = True
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, handle)
        except (OSError, ValueError):
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="polybtc BTC 5-minute watcher. Paper unless live mode is enabled locally.")
    parser.add_argument("--check", action="store_true", help="Validate local config. No network and no orders.")
    parser.add_argument("--kill", action="store_true", help="Latch logs/KILL so new entries stay off. Does not start the bot.")
    parser.add_argument("--clear-kill", action="store_true", help="Remove logs/KILL. Does not start the bot or enable live mode.")
    parser.add_argument("--cancel-all", action="store_true", help="Cancel resting account orders and latch the kill switch. Places nothing.")
    args = parser.parse_args()
    chosen = [args.check, args.kill, args.clear_kill, args.cancel_all]
    if sum(bool(item) for item in chosen) > 1:
        parser.error("use only one of --check, --kill, --clear-kill, or --cancel-all")
    kill_path = os.path.join(LOG, "KILL")
    if args.check:
        persist.load_env_file(os.path.join(HERE, ".env"))
        code, text = format_check(CFG, os.environ, os.path.exists(kill_path), os.path.exists(os.path.join(HERE, ".env")))
        print(text)
        sys.exit(code)
    if args.kill:
        write_kill_file(kill_path)
        print("kill file written; new entries stay off. The bot was not started and no order was sent.")
        print("Stop a foreground bot with Ctrl+C in its terminal. Remove the latch with: python bot.py --clear-kill")
        sys.exit(0)
    if args.clear_kill:
        removed = clear_kill_file(kill_path)
        print("kill file removed." if removed else "kill file was not present.")
        print("The bot was not started. Live mode stays off unless config.toml and POLYBTC_LIVE_CONFIRM=YES are both set.")
        sys.exit(0)
    _install_signals()
    if args.cancel_all:
        sys.exit(asyncio.run(cancel_all()))
    asyncio.run(main())
