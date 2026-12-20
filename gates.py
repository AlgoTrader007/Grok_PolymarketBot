"""Entry gates for BTC 5-minute Up/Down. Pure functions; no orders and no model changes.

The probability model in model.py is not modified here. Fees use that module's
formula, which matches the published taker fee when the market exponent is 1:
fee = shares * rate * p * (1 - p), rounded to 5 decimal places in USDC.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

import model

DUST_USD = Decimal("0.01")
# Inclusive ask band. Exactly these prices are allowed; the ask itself is compared,
# not ask plus fee. Code defaults apply when config.toml omits the key.
DEFAULT_MIN_PRICE = 0.30
DEFAULT_MAX_PRICE = 0.65
DEFAULT_EDGE_THRESHOLD = 0.05
# Displayed depth must cover stake * this. The order itself stays the stake.
DEFAULT_DEPTH_CUSHION_MULT = 1.5
# Live cap may sit this many ticks above the last ask the stake consumes.
DEFAULT_LIMIT_PRICE_EXTRA_TICKS = 1
OFFICIAL_GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
PROXY_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "SOCKS_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "socks_proxy",
)


def _d(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def quantize_fee(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)


def fee_per_share(price: Decimal, rate: Decimal, exponent: Decimal) -> Decimal:
    """Same formula as model.fee_per_share, evaluated in Decimal for the order gate."""
    base = price * (Decimal(1) - price)
    if exponent == 1:
        return rate * base
    return rate * (base ** exponent)


def fee_usd(shares: Decimal, price: Decimal, rate: Decimal, exponent: Decimal) -> Decimal:
    return quantize_fee(shares * fee_per_share(price, rate, exponent))


def entry_fee_estimate(stake, price, rate, exponent) -> Decimal:
    """Taker fee for buying `stake` notional at `price`. Zero when the price cannot be a buy."""
    stake_d = _d(stake)
    price_d = _d(price)
    rate_d = _d(rate)
    exp_d = _d(exponent)
    if None in (stake_d, price_d, rate_d, exp_d):
        return Decimal(0)
    if stake_d <= 0 or price_d <= 0 or price_d >= 1:
        return Decimal(0)
    return fee_usd(stake_d / price_d, price_d, rate_d, exp_d)


def on_tick(price: Decimal, tick: Decimal) -> bool:
    if tick <= 0:
        return False
    steps = price / tick
    return abs(steps - steps.to_integral_value()) <= Decimal("0.0000001")


def effective_tick(*values) -> Decimal | None:
    """Coarsest tick that still conforms to every known tick, or None if they conflict.

    A 0.01 book tick and a 0.001 CLOB minimum tick are compatible: 0.01 is used.
    """
    ticks: list[Decimal] = []
    for value in values:
        tick = _d(value)
        if tick is None or tick <= 0:
            continue
        ticks.append(tick)
    if not ticks:
        return None
    coarse = max(ticks)
    for tick in ticks:
        ratio = coarse / tick
        if abs(ratio - ratio.to_integral_value()) > Decimal("0.000001"):
            return None
    return coarse


def strictest_min_size(*values) -> Decimal | None:
    sizes = [item for item in (_d(v) for v in values) if item is not None and item > 0]
    if not sizes:
        return None
    return max(sizes)


def ptb_is_fresh(start: int, received_wall: float | None, max_lag_s: float) -> bool:
    """True only when the start-second TWAP was received live, not backfilled later."""
    if received_wall is None:
        return False
    return (start - 2) <= float(received_wall) <= start + float(max_lag_s) + 2


def point_is_fresh(data_ts: float | None, received_wall: float | None, now: float, max_lag_s: float) -> bool:
    if data_ts is None or received_wall is None:
        return False
    if now - float(data_ts) > max_lag_s:
        return False
    if now - float(received_wall) > max_lag_s:
        return False
    if float(received_wall) - float(data_ts) > max_lag_s + 2:
        return False
    return True


def window_has_feed_gap(keys, window_start: int, now_s: int, max_gap_s: float) -> bool:
    """True when this window's spot series has a hole longer than the staleness limit.

    The hole stays visible after the feed recovers, so the window is not traded
    on a price that skipped the gap.
    """
    inside = sorted(int(k) for k in keys if window_start <= int(k) <= now_s)
    if not inside:
        return True
    if inside[0] - window_start > max_gap_s:
        return True
    prev = inside[0]
    for key in inside[1:]:
        if key - prev > max_gap_s:
            return True
        prev = key
    if now_s - inside[-1] > max_gap_s:
        return True
    return False


# Gamma `version` values this bot will trade. v1 is CTF. v2 is Polymarket
# Protocol V2 (new markets from 2026-12-01 14:00 ET). Anything else, including
# v3, stays blocked.
ACCEPTED_VERSIONS = {"v1", "v2"}


def market_version(market: dict) -> str:
    raw = market.get("version")
    if raw is None or str(raw).strip() == "":
        return "v1"
    return str(raw).strip().lower()


def _crypto_config_ok(config: dict, *, required: bool) -> tuple[bool, str]:
    if not config:
        return (False, "crypto_config") if required else (True, "ok")
    asset = str(config.get("asset") or "").lower()
    duration = str(config.get("duration") or "")
    lookback = config.get("twapLookbackSeconds")
    if asset != "btc" or duration != "5m":
        return False, "crypto_config"
    try:
        lookback_s = None if lookback is None else int(lookback)
    except (TypeError, ValueError):
        return False, "twap_lookback"
    if required:
        if config.get("twapEnabled") is not True:
            return False, "twap_disabled"
        if lookback_s != 60:
            return False, "twap_lookback"
        return True, "ok"
    if config.get("twapEnabled") is False:
        return False, "twap_disabled"
    if lookback_s is not None and lookback_s != 60:
        return False, "twap_lookback"
    return True, "ok"


def _resolution_source_ok(source: str, *, required: bool) -> tuple[bool, str]:
    if not source:
        return (False, "resolution_source") if required else (True, "ok")
    lowered = source.lower()
    if "chain.link" not in lowered or "twap" not in lowered:
        return False, "resolution_source"
    # v2 must name the 60-second stream, not only the word "twap".
    if required and "60" not in lowered:
        return False, "resolution_source"
    return True, "ok"


def market_rules_ok(market: dict) -> tuple[bool, str]:
    """BTC 5-minute Chainlink TWAP60 Up/Down only. Anything else is not traded.

    v1 and v2 are accepted. v2 is accepted only with a BTC 5-minute slug, a
    300-second window, a Chainlink TWAP60 resolution source, crypto config
    lookback 60, and both outcome ids. Unknown versions are refused.
    """
    start = market.get("start")
    slug = market.get("slug") or ""
    if start is None or slug != f"btc-updown-5m-{int(start)}":
        return False, "slug"
    if int(market.get("end") or 0) - int(start) != 300:
        return False, "duration"
    version = market_version(market)
    if version not in ACCEPTED_VERSIONS:
        return False, "version"
    source_ok, source_reason = _resolution_source_ok(
        str(market.get("resolution_source") or ""), required=(version == "v2"),
    )
    if not source_ok:
        return False, source_reason
    config_ok, config_reason = _crypto_config_ok(
        market.get("crypto_config") or {}, required=(version == "v2"),
    )
    if not config_ok:
        return False, config_reason
    if not market.get("up") or not market.get("down"):
        return False, "tokens"
    return True, "ok"


def fee_rates_conflict(gamma_rate, gamma_exponent, clob_fee) -> bool:
    """True when CLOB fee details disagree with Gamma's fee schedule.

    The taker rate is `fd.r` (0.05, exponent 1, on BTC 5-minute markets checked
    2026-12-04). `takerBaseFee`, CLOB `tbf`/`mbf`, and `GET /fee-rate` `base_fee`
    are 1000 on those markets and are not this rate. Comparing 1000 to 0.05
    would block every window.
    """
    if not isinstance(clob_fee, dict):
        return False
    rate = clob_fee.get("r")
    if rate is None or gamma_rate is None:
        return False
    try:
        if abs(Decimal(str(rate)) - Decimal(str(gamma_rate))) > Decimal("0.0001"):
            return True
        exponent = clob_fee.get("e")
        if exponent is not None and gamma_exponent is not None:
            if Decimal(str(exponent)) != Decimal(str(gamma_exponent)):
                return True
    except Exception:
        return True
    return False


def geoblock_allows(payload, error: str | None = None) -> tuple[bool, str]:
    """Fail closed. Official flag is `blocked`. US is refused even if that flag were false."""
    if error:
        return False, "geoblock_unreachable"
    if not isinstance(payload, dict):
        return False, "geoblock_malformed"
    if "blocked" not in payload or not isinstance(payload.get("blocked"), bool):
        return False, "geoblock_malformed"
    if payload.get("blocked") is True:
        return False, "geoblock_blocked"
    country = str(payload.get("country") or "").strip().upper()
    if not country:
        return False, "geoblock_malformed"
    if country in {"US", "UM"}:
        return False, "geoblock_us"
    return True, "ok"


def proxy_env_set(environ: dict) -> list[str]:
    return [name for name in PROXY_ENV_NAMES if str(environ.get(name) or "").strip()]


def resolve_depth_cushion(value) -> Decimal:
    """Stake multiplier for the depth check. Unusable values use 1.5.

    The order size stays the stake. This only decides whether the displayed
    book is thick enough. A number below 1 is not used.
    """
    number = _d(value)
    if number is None or not number.is_finite() or number < 1:
        return Decimal(str(DEFAULT_DEPTH_CUSHION_MULT))
    return number


def resolve_extra_ticks(value) -> int:
    """Whole ticks the live cap may sit above the last ask the stake needs.

    Unusable values use 1. A negative or fractional value is not used.
    """
    if isinstance(value, bool):
        return DEFAULT_LIMIT_PRICE_EXTRA_TICKS
    number = _d(value)
    if number is None or not number.is_finite() or number < 0 or number != number.to_integral_value():
        return DEFAULT_LIMIT_PRICE_EXTRA_TICKS
    return int(number)


def raise_limit_price(
    limit: Decimal | None,
    tick: Decimal | None,
    extra_ticks: int,
    cap: Decimal,
    fair: Decimal,
    rate: Decimal,
    exponent: Decimal,
    edge_need: Decimal,
) -> Decimal | None:
    """Highest tick at or above `limit` that stays inside the band and the edge.

    Walks up at most `extra_ticks` steps of `tick`. A missing tick does not move
    the price. Stops at the first candidate that is above `cap`, not strictly
    below 1, off the tick, or short of `edge_need` after the fee. Inside this
    band a higher price has less edge, so the last price that passed is the
    highest that passes.
    """
    if limit is None or tick is None or tick <= 0 or extra_ticks <= 0:
        return limit
    best = limit
    for step in range(1, int(extra_ticks) + 1):
        candidate = limit + tick * step
        if candidate >= 1 or candidate > cap or not on_tick(candidate, tick):
            break
        per = fee_per_share(candidate, rate, exponent)
        if fair - (candidate + per) < edge_need:
            break
        best = candidate
    return best


def trader_band(trader: dict | None) -> dict:
    """Resolve the ask band, the depth cushion, and the limit-price headroom.

    Missing keys use the code defaults (floor 0.30, cap 0.65, edge 0.05, cushion
    1.5, one extra tick). An explicit price or edge, including 0, is kept. Paper
    and live both read this so the entry decision cannot diverge. Config loading
    rejects a cushion below 1 and a non-integer tick count before any entry.
    """
    trader = trader or {}
    cushion = trader["depth_cushion_mult"] if "depth_cushion_mult" in trader else DEFAULT_DEPTH_CUSHION_MULT
    ticks = trader["limit_price_extra_ticks"] if "limit_price_extra_ticks" in trader else DEFAULT_LIMIT_PRICE_EXTRA_TICKS
    return {
        "min_price": float(trader["min_price"]) if "min_price" in trader else DEFAULT_MIN_PRICE,
        "max_price": float(trader["max_price"]) if "max_price" in trader else DEFAULT_MAX_PRICE,
        "edge_threshold": float(trader["edge_threshold"]) if "edge_threshold" in trader else DEFAULT_EDGE_THRESHOLD,
        "depth_cushion_mult": float(resolve_depth_cushion(cushion)),
        "limit_price_extra_ticks": resolve_extra_ticks(ticks),
    }


def evaluate_entry(
    *,
    fair: float,
    asks: list[tuple[float, float]],
    fee_rate: float,
    fee_exp: float,
    max_price: float,
    edge_threshold: float,
    size_usd: float,
    min_shares: float,
    tick,
    min_order_size,
    book_age_s: float | None,
    book_exchange_age_s: float | None,
    max_book_age_s: float,
    feed_fresh: bool,
    ptb_fresh: bool,
    feed_gap: bool,
    secs_left: float,
    min_secs_left: float,
    elapsed: float,
    min_secs_elapsed: float,
    side: str,
    occupied_side: str | None,
    kill: bool,
    rules_ok: bool,
    rules_reason: str | None = None,
    accepting,
    live: bool,
    live_entry_allowed: bool,
    min_price: float = DEFAULT_MIN_PRICE,
    open_cost_usd: float = 0.0,
    reserved_usd: float = 0.0,
    max_open_cost_usd: float = 0.0,
    depth_cushion_mult: float = DEFAULT_DEPTH_CUSHION_MULT,
    limit_price_extra_ticks: int = DEFAULT_LIMIT_PRICE_EXTRA_TICKS,
    balance_usd: float | None = None,
    allowance_usd: float | None = None,
) -> dict:
    """Decide whether one side may be entered. A skip never returns a reduced stake.

    The band is inclusive and uses the ask, the same number the cap has always used,
    not ask plus fee. Exactly min_price (default 0.30) and exactly max_price
    (default 0.65) are allowed. A best ask strictly below the floor skips the
    whole entry with `price_floor`, even when a higher ask sits behind it: a
    marketable buy takes the cheapest asks up to the cap and would buy the
    cheap quote. A best ask strictly above the cap skips with `price_cap`.

    Valid asks (inside the band, on the tick, and clearing the edge) must cover
    `size_usd * depth_cushion_mult` or the side is `insufficient_depth`. The
    returned shares, cost, and VWAP are still the stake, not the cushion, and
    they use the displayed ask prices. `limit_price` may then rise by whole
    ticks, and only while each candidate stays at or below the cap, below 1,
    on the tick, and still clears the edge. A missing tick does not raise it.
    Paper and live call this same function.
    """
    rate = Decimal(str(fee_rate))
    exponent = Decimal(str(fee_exp))
    cap = Decimal(str(max_price))
    floor = Decimal(str(min_price))
    edge_need = Decimal(str(edge_threshold))
    stake = Decimal(str(size_usd))
    fair_d = Decimal(str(fair))
    cushion = resolve_depth_cushion(depth_cushion_mult)
    extra_ticks = resolve_extra_ticks(limit_price_extra_ticks)
    depth_need = stake * cushion
    tick_d = _d(tick)
    min_size = strictest_min_size(min_order_size, min_shares)
    reasons: list[str] = []
    if kill:
        reasons.append("kill_switch")
    if not rules_ok:
        detail = str(rules_reason or "").strip()
        if detail and detail != "ok":
            reasons.append(f"market_rules:{detail}")
        else:
            reasons.append("market_rules")
    if feed_gap or not feed_fresh:
        reasons.append("feed_stale")
    if not ptb_fresh:
        reasons.append("ptb_stale")
    if secs_left < min_secs_left:
        reasons.append("too_late")
    if elapsed < min_secs_elapsed:
        reasons.append("too_early")
    if book_age_s is None or book_age_s > max_book_age_s:
        reasons.append("book_stale")
    elif book_exchange_age_s is not None and book_exchange_age_s > max_book_age_s:
        reasons.append("book_stale")
    if accepting is False:
        reasons.append("not_accepting")
    if live and not live_entry_allowed:
        reasons.append("live_not_allowed")
    if occupied_side and occupied_side != side:
        reasons.append("opposite_side")
    elif occupied_side == side:
        reasons.append("already_entered")
    if live and stake > 0 and (Decimal(str(open_cost_usd)) + Decimal(str(reserved_usd)) + stake) > Decimal(str(max_open_cost_usd)):
        reasons.append("exposure_cap")
    if live and (tick_d is None or _d(min_order_size) is None):
        reasons.append("constraints_unknown")
    if live and balance_usd is not None:
        fee_price = cap
        tradable = []
        for raw_price, _raw_size in asks:
            price = _d(raw_price)
            if price is not None and Decimal(0) < price <= cap:
                tradable.append(price)
        if tradable:
            fee_price = min(tradable)
        fee_est = entry_fee_estimate(stake, fee_price, rate, exponent)
        spendable = Decimal(str(balance_usd))
        if allowance_usd is not None:
            spendable = min(spendable, Decimal(str(allowance_usd)))
        if spendable < stake + fee_est:
            reasons.append("insufficient_balance")

    best = None
    best_edge = None
    best_fee = None
    best_size = None
    limit_price = None
    shares = Decimal(0)
    cost = Decimal(0)
    fee = Decimal(0)
    depth_cost = Decimal(0)
    saw_off_tick = False
    asks = sorted(asks, key=lambda item: (item[0] is None, item[0]))
    for raw_price, raw_size in asks:
        price = _d(raw_price)
        size = _d(raw_size)
        if price is None or size is None or size <= 0 or price <= 0 or price >= 1:
            continue
        if tick_d is not None and not on_tick(price, tick_d):
            saw_off_tick = True
            break
        if price > cap:
            if best is None:
                per = fee_per_share(price, rate, exponent)
                best = price
                best_edge = fair_d - (price + per)
                best_fee = per
                best_size = size
            break
        if price < floor:
            # Cheapest displayed ask is too cheap. Do not walk up to a higher ask:
            # the order that would be sent cannot exclude this quote.
            if best is None:
                per = fee_per_share(price, rate, exponent)
                best = price
                best_edge = fair_d - (price + per)
                best_fee = per
                best_size = size
            break
        per = fee_per_share(price, rate, exponent)
        edge = fair_d - (price + per)
        if best is None:
            best = price
            best_edge = edge
            best_fee = per
            best_size = size
        if edge < edge_need:
            break
        # Full size at this price counts as depth. The fill stops at the stake.
        depth_cost += size * price
        room = stake - cost
        if room > 0:
            take = min(size, room / price)
            shares += take
            cost += take * price
            fee += take * per
            limit_price = price
        if cost + DUST_USD >= stake and depth_cost + DUST_USD >= depth_need:
            break
    fee = quantize_fee(fee)
    if best is None and not asks:
        level_reason = "no_book"
    elif best is not None and best < floor:
        level_reason = "price_floor"
    elif best is None and asks and _d(asks[0][0]) is not None and _d(asks[0][0]) > cap:
        level_reason = "price_cap"
    elif best is not None and best > cap:
        level_reason = "price_cap"
    elif best_edge is not None and best_edge < edge_need:
        level_reason = "edge"
    elif saw_off_tick and cost + DUST_USD < stake:
        level_reason = "off_tick"
    elif cost + DUST_USD < stake or depth_cost + DUST_USD < depth_need:
        level_reason = "insufficient_depth"
    elif min_size is not None and shares < min_size:
        level_reason = "below_min_size"
    else:
        level_reason = None
    if level_reason:
        reasons.append(level_reason)
    # The cushion is a gate, not a larger order. Headroom is only a higher cap.
    book_short = cost + DUST_USD < stake or depth_cost + DUST_USD < depth_need
    if not book_short and limit_price is not None:
        limit_price = raise_limit_price(
            limit_price, tick_d, extra_ticks, cap, fair_d, rate, exponent, edge_need,
        )
    if book_short:
        shares = Decimal(0)
        cost = Decimal(0)
        fee = Decimal(0)
        limit_price = None
    vwap = (cost / shares) if shares > 0 else None
    net_edge = (fair_d - vwap - (fee / shares)) if shares > 0 else best_edge
    action = "enter" if not reasons and shares > 0 and cost + DUST_USD >= stake else "skip"
    return {
        "action": action,
        "reasons": reasons,
        "shares": float(shares),
        "cost_usd": float(cost),
        "fee_usd": float(fee),
        "vwap": float(vwap) if vwap is not None else None,
        "best_ask": float(best) if best is not None else None,
        "best_ask_size": float(best_size) if best_size is not None else None,
        "edge": float(best_edge) if best_edge is not None else None,
        "net_edge": float(net_edge) if net_edge is not None else None,
        "fee_per_share": float(best_fee) if best_fee is not None else None,
        "limit_price": float(limit_price) if limit_price is not None else None,
    }


def reference_fee_matches_model() -> bool:
    """Guard: the gate fee and model.fee_per_share stay the same formula."""
    price = 0.7
    rate = 0.07
    got = float(fee_per_share(Decimal(str(price)), Decimal(str(rate)), Decimal(1)))
    return abs(got - model.fee_per_share(price, rate, 1)) < 1e-12
