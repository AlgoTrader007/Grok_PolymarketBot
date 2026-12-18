#!/usr/bin/env python3
"""Read-only analytics for the polybtc dashboard.

Reads logs beside this project. It does not import the trading loop, does not
load the environment file, and does not send orders. Realized PnL includes only
rows that pass ``settlement.row_is_official``. Every range, bucket, and label
uses America/New_York, regardless of the machine clock.
"""
from __future__ import annotations

import csv
import io
import json
import math
import threading
import time
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import ladder
import persist
import settlement
import skip_report
import view

ET = __import__("zoneinfo").ZoneInfo("America/New_York")
STALE_AFTER_S = view.STALE_AFTER_S
PRESETS = ("today", "yesterday", "7d", "30d", "week", "month", "all", "custom")
GROUPS = ("hour", "day", "week", "month")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
PRICE_LABELS = ("< 0.30", "0.30–0.40", "0.40–0.50", "0.50–0.55", "0.55–0.60", "0.60–0.65", "> 0.65", "unknown")
EDGE_LABELS = ("< 0", "0–0.02", "0.02–0.05", "0.05–0.08", "0.08–0.12", "≥ 0.12", "unknown")
FAIR_LABELS = ("< 0.50", "0.50–0.55", "0.55–0.60", "0.60–0.70", "0.70–0.80", "0.80–0.90", "0.90–1.00", "unknown")
TTE_LABELS = ("0–30s", "30–60s", "1–2m", "2–3m", "3–4m", "4–5m", "unknown")
NUMERIC_SORTS = {
    "pnl", "pnl_usd", "fee", "fee_usd", "cost", "cost_usd", "ask", "ask_vwap", "best_ask",
    "edge", "fair", "fair_prob", "shares", "secs_left", "secs_left_at_entry", "sigma_ann",
    "fee_per_share", "price_to_beat", "final_price",
}


def _num(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(ET).isoformat(timespec="seconds")


def parse_dt(text, tz=ET) -> datetime | None:
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(ET)


def secret_values(obj) -> list[str]:
    """Secret-key values, so a copy of one in another field can be redacted."""
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in persist._SECRET_KEYS and isinstance(value, str):
                found.append(value)
            else:
                found.extend(secret_values(value))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.extend(secret_values(item))
    return found


def redact_public(obj, extra_secrets=()):
    """Drop secret keys and replace known secret values. Uses ``persist.redact_obj``."""
    secrets = [item for item in extra_secrets if isinstance(item, str)]
    secrets.extend(secret_values(obj))
    return persist.redact_obj(obj, secrets)


def public_config(cfg: dict | None) -> dict:
    """Allowlisted settings safe to show in the browser."""
    cleaned = redact_public(cfg if isinstance(cfg, dict) else {})
    app = cleaned.get("app") if isinstance(cleaned.get("app"), dict) else {}
    live = cleaned.get("live") if isinstance(cleaned.get("live"), dict) else {}
    trader = cleaned.get("trader") if isinstance(cleaned.get("trader"), dict) else {}
    ladder_cfg = cleaned.get("ladder") if isinstance(cleaned.get("ladder"), dict) else {}
    feed_cfg = cleaned.get("feed") if isinstance(cleaned.get("feed"), dict) else {}
    trader_keys = (
        "edge_threshold", "min_price", "max_price", "size_usd", "min_shares",
        "min_secs_left", "min_secs_elapsed", "max_feed_lag_s", "max_book_age_s", "fee_rate_default",
        "depth_cushion_mult", "limit_price_extra_ticks",
    )
    ladder_keys = (
        "enabled", "start_bankroll", "risk_pct", "rungs", "max_stake_usd", "window_trades",
        "warmup_trades", "target_win_rate", "probation_win_rate", "kelly_fraction",
        "dd_half", "dd_probation", "start_time",
    )
    summary = {
        "timezone": str(app.get("timezone") or "America/New_York"),
        "display_timezone": "America/New_York",
        "log_dir": str(app.get("log_dir") or "logs"),
        "live_enabled": bool(live.get("enabled")),
        "paper_default": not bool(live.get("enabled")),
        "order_type": live.get("order_type"),
        "max_open_cost_usd": live.get("max_open_cost_usd"),
        "trader": {key: trader.get(key) for key in trader_keys},
        "ladder": {key: ladder_cfg.get(key) for key in ladder_keys},
        "feed_source": feed_cfg.get("source") or "polybolt",
        "orders": "not sent",
    }
    return redact_public(summary)


def read_bytes(path: Path, retries: int = 6, sleep=time.sleep) -> bytes:
    """Read a file the bot may be replacing. A lock is retried; other errors propagate."""
    last = None
    delay = 0.02
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise
        except OSError as exc:
            if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) not in {5, 32}:
                raise
            last = exc
        if attempt + 1 == attempts:
            if last is not None:
                raise last
            raise OSError(f"could not read {path.name}")
        sleep(delay)
        delay = min(delay * 2, 0.25)
    raise OSError(f"could not read {path.name}")


def load_toml(path: Path) -> dict:
    raw = read_bytes(path)
    loaded = tomllib.loads(raw.decode("utf-8-sig"))
    if not isinstance(loaded, dict):
        raise ValueError("config is not a table")
    return loaded


@dataclass
class Trade:
    id: str
    entry: datetime | None
    settle: datetime
    pnl: float | None
    fee: float
    cost: float
    result: str
    slug: str
    side: str
    ask: float | None
    edge: float | None
    fair: float | None
    shares: float | None
    secs_left: float | None
    official: bool
    fields: dict
    mode: str = "unknown"


@dataclass
class ParsedTrades:
    trades: list[Trade] = field(default_factory=list)
    columns: list[str] = field(default_factory=lambda: list(settlement.CSV_FIELDS))
    dropped: int = 0


def _trade_from_row(row: dict, official: bool) -> Trade | None:
    entry_text = str(row.get("entry_time_la") or "")
    settle = parse_dt(row.get("settle_time_la")) or parse_dt(entry_text)
    if settle is None:
        return None
    pnl = _num(row.get("pnl_usd"))
    if official and pnl is None:
        return None
    slug = str(row.get("slug") or "")
    side = str(row.get("side") or "")
    fields = {key: "" if value is None else str(value) for key, value in row.items()}
    mode = settlement.stored_mode(row)
    fields["mode"] = mode
    return Trade(
        id=f"{slug}|{side}|{entry_text}",
        entry=parse_dt(entry_text),
        settle=settle,
        pnl=pnl,
        fee=_num(row.get("fee_usd")) or 0.0,
        cost=_num(row.get("cost_usd")) or 0.0,
        result=str(row.get("result") or ""),
        slug=slug,
        side=side,
        ask=_num(row.get("ask_vwap")),
        edge=_num(row.get("edge")),
        fair=_num(row.get("fair_prob")),
        shares=_num(row.get("shares")),
        secs_left=_num(row.get("secs_left_at_entry")),
        official=official,
        fields=fields,
        mode=mode,
    )


def parse_trades(text: str) -> ParsedTrades:
    """One row per entry. A later official settlement replaces an earlier row for that entry.

    Rows that fail ``settlement.row_is_official`` stay in the list with
    ``official`` false. They are not realized PnL. A row with no timestamp is dropped.
    """
    chosen: dict[tuple, Trade] = {}
    order: list[tuple] = []
    columns = list(settlement.CSV_FIELDS)
    dropped = 0
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    for row in reader:
        if not isinstance(row, dict):
            dropped += 1
            continue
        for key in row:
            if key and key not in columns:
                columns.append(key)
        official = settlement.row_is_official(row)
        key = (row.get("slug"), row.get("side"), row.get("entry_time_la"))
        if key in chosen and chosen[key].official and not official:
            continue
        trade = _trade_from_row(row, official)
        if trade is None:
            dropped += 1
            continue
        if key not in chosen:
            order.append(key)
        chosen[key] = trade
    trades = [chosen[key] for key in order]
    trades.sort(key=lambda item: (item.settle, item.id))
    return ParsedTrades(trades=trades, columns=columns, dropped=dropped)


def official_trades(trades: list[Trade]) -> list[Trade]:
    return [trade for trade in trades if trade.official and trade.pnl is not None]


def day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=ET)


def range_bounds(preset: str, start: str | None, end: str | None, now: datetime) -> tuple[datetime | None, datetime | None]:
    """Inclusive start and exclusive end in America/New_York. ``None`` means unbounded."""
    if preset not in PRESETS:
        raise ValueError(f"unknown range {preset}")
    now = now.astimezone(ET)
    today = now.date()
    if preset == "today":
        return day_start(today), day_start(today + timedelta(days=1))
    if preset == "yesterday":
        yesterday = today - timedelta(days=1)
        return day_start(yesterday), day_start(today)
    if preset == "7d":
        return day_start(today - timedelta(days=6)), day_start(today + timedelta(days=1))
    if preset == "30d":
        return day_start(today - timedelta(days=29)), day_start(today + timedelta(days=1))
    if preset == "week":
        monday = today - timedelta(days=today.weekday())
        return day_start(monday), day_start(today + timedelta(days=1))
    if preset == "month":
        return day_start(today.replace(day=1)), day_start(today + timedelta(days=1))
    if preset == "all":
        return None, None
    if not start or not end:
        raise ValueError("custom range needs start and end dates (YYYY-MM-DD)")
    try:
        start_day = date.fromisoformat(start)
        end_day = date.fromisoformat(end)
    except ValueError as exc:
        raise ValueError("dates must be YYYY-MM-DD") from exc
    if end_day < start_day:
        raise ValueError("end date is before start date")
    return day_start(start_day), day_start(end_day + timedelta(days=1))


def in_bounds(moment: datetime | None, start: datetime | None, end: datetime | None) -> bool:
    if moment is None:
        return start is None and end is None
    moment = moment.astimezone(ET)
    if start is not None and moment < start:
        return False
    if end is not None and moment >= end:
        return False
    return True


def select_trades(trades: list[Trade], start: datetime | None, end: datetime | None) -> list[Trade]:
    return [trade for trade in trades if in_bounds(trade.settle, start, end)]


def drawdown_curve(pnls: list[float]) -> tuple[list[float], list[float], float, float | None]:
    """Equity, drawdown from the running peak, max drawdown in dollars, and max drawdown as a fraction of the peak.

    The peak starts at 0. The percent is ``None`` when the curve never rises above 0.
    """
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    max_pct = None
    curve: list[float] = []
    downs: list[float] = []
    for value in pnls:
        equity += value
        peak = max(peak, equity)
        down = peak - equity
        max_dd = max(max_dd, down)
        if peak > 0:
            frac = down / peak
            max_pct = frac if max_pct is None else max(max_pct, frac)
        curve.append(equity)
        downs.append(down)
    return curve, downs, max_dd, max_pct


def current_streak(results: list[str]) -> tuple[int, str]:
    if not results:
        return 0, ""
    last = results[-1]
    count = 0
    for result in reversed(results):
        if result != last:
            break
        count += 1
    return count, last


def longest_streaks(results: list[str]) -> tuple[int, int]:
    best_win = 0
    best_loss = 0
    run = 0
    previous = None
    for result in results:
        if result == previous:
            run += 1
        else:
            previous = result
            run = 1
        if result == "WIN":
            best_win = max(best_win, run)
        elif result == "LOSS":
            best_loss = max(best_loss, run)
    return best_win, best_loss


def streak_label(count: int, result: str) -> str:
    if count <= 0 or result not in ("WIN", "LOSS"):
        return "—"
    if result == "WIN":
        word = "win" if count == 1 else "wins"
    else:
        word = "loss" if count == 1 else "losses"
    return f"{count} {word}"


def period_key(moment: datetime, group: str) -> str:
    if group not in GROUPS:
        raise ValueError(f"unknown grouping {group}")
    local = moment.astimezone(ET)
    if group == "hour":
        return local.strftime("%Y-%m-%d %H:00")
    if group == "day":
        return local.date().isoformat()
    if group == "week":
        monday = local.date() - timedelta(days=local.weekday())
        return monday.isoformat()
    return local.strftime("%Y-%m")


def _next_period(moment: datetime, group: str) -> datetime:
    local = moment.astimezone(ET)
    if group == "hour":
        base = local.replace(minute=0, second=0, microsecond=0)
        return base + timedelta(hours=1)
    if group == "day":
        return day_start(local.date() + timedelta(days=1))
    if group == "week":
        monday = local.date() - timedelta(days=local.weekday())
        return day_start(monday + timedelta(days=7))
    year = local.year + (1 if local.month == 12 else 0)
    month = 1 if local.month == 12 else local.month + 1
    return day_start(date(year, month, 1))


def _period_label(key: str, group: str) -> str:
    if group == "hour":
        parsed = datetime.strptime(key, "%Y-%m-%d %H:00").replace(tzinfo=ET)
        hour = parsed.hour
        suffix = "AM" if hour < 12 else "PM"
        shown = hour % 12 or 12
        return f"{parsed.strftime('%b')} {parsed.day} {shown} {suffix}"
    if group == "day":
        parsed = date.fromisoformat(key)
        return f"{parsed.strftime('%b')} {parsed.day}"
    if group == "week":
        parsed = date.fromisoformat(key)
        return f"Week of {parsed.strftime('%b')} {parsed.day}"
    year, month = key.split("-", 1)
    parsed = date(int(year), int(month), 1)
    return parsed.strftime("%b %Y")


def _period_span(key: str, group: str) -> tuple[str, str]:
    """Inclusive ET dates covered by one bucket, for click-through."""
    if group == "hour":
        day = key.split(" ", 1)[0]
        return day, day
    if group == "day":
        return key, key
    if group == "week":
        start = date.fromisoformat(key)
        end = start + timedelta(days=6)
        return start.isoformat(), end.isoformat()
    year, month = (int(part) for part in key.split("-", 1))
    start = date(year, month, 1)
    if month == 12:
        end = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        end = date(year, month + 1, 1) - timedelta(days=1)
    return start.isoformat(), end.isoformat()


def _filled_keys(trades: list[Trade], group: str, start: datetime | None, end: datetime | None) -> list[str]:
    if not trades and (start is None or end is None):
        return []
    fill_start = start or trades[0].settle
    fill_end = end or (_next_period(trades[-1].settle, group))
    span = fill_end - fill_start
    if group == "hour" and span > timedelta(days=14):
        return sorted({period_key(trade.settle, group) for trade in trades})
    keys = []
    seen = set()
    cursor = fill_start.astimezone(ET)
    guard = 0
    while cursor < fill_end and guard < 4000:
        key = period_key(cursor, group)
        if key not in seen:
            seen.add(key)
            keys.append(key)
        nxt = _next_period(cursor, group)
        if nxt <= cursor:
            break
        cursor = nxt
        guard += 1
    return keys


def breakeven_win_rate(trades: list[Trade]) -> float | None:
    """Win rate that would make expectancy zero at the observed average win and average loss.

    When one side is missing, fall back to stake plus fees divided by shares, which is
    the price paid per $1 of winning payout.
    """
    wins = [trade.pnl for trade in trades if trade.result == "WIN" and trade.pnl is not None]
    losses = [trade.pnl for trade in trades if trade.result == "LOSS" and trade.pnl is not None]
    if wins and losses:
        avg_win = sum(wins) / len(wins)
        avg_loss = sum(losses) / len(losses)
        denom = avg_win - avg_loss
        if denom > 0:
            return (-avg_loss) / denom
    shares = sum(trade.shares or 0.0 for trade in trades)
    paid = sum((trade.cost or 0.0) + (trade.fee or 0.0) for trade in trades)
    if shares > 0:
        return paid / shares
    return None


def _extreme(trades: list[Trade], result: str, pick) -> dict | None:
    chosen = [trade for trade in trades if trade.result == result and trade.pnl is not None]
    if not chosen:
        return None
    trade = pick(chosen)
    return {
        "pnl": trade.pnl,
        "id": trade.id,
        "slug": trade.slug,
        "side": trade.side,
        "result": trade.result,
        "settle_et": _iso(trade.settle),
        "entry_et": _iso(trade.entry),
    }


def build_kpis(trades: list[Trade]) -> dict:
    ordered = sorted(trades, key=lambda item: (item.settle, item.id))
    pnls = [trade.pnl or 0.0 for trade in ordered]
    curve, downs, max_dd, max_pct = drawdown_curve(pnls)
    wins = [trade for trade in ordered if trade.result == "WIN"]
    losses = [trade for trade in ordered if trade.result == "LOSS"]
    count = len(ordered)
    net = curve[-1] if curve else 0.0
    stake = sum(trade.cost for trade in ordered)
    fees = sum(trade.fee for trade in ordered)
    win_pnls = [trade.pnl for trade in wins if trade.pnl is not None]
    loss_pnls = [trade.pnl for trade in losses if trade.pnl is not None]
    gross_win = sum(win_pnls)
    gross_loss = sum(loss_pnls)
    if gross_loss < 0:
        profit_factor = gross_win / abs(gross_loss)
        profit_factor_infinite = False
    elif gross_win > 0:
        profit_factor = None
        profit_factor_infinite = True
    else:
        profit_factor = None
        profit_factor_infinite = False
    win_rate = (len(wins) / count) if count else None
    be = breakeven_win_rate(ordered) if count else None
    streak_count, streak_result = current_streak([trade.result for trade in ordered])
    longest_win, longest_loss = longest_streaks([trade.result for trade in ordered])
    return {
        "net": net,
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "breakeven_win_rate": be,
        "win_rate_edge": None if win_rate is None or be is None else win_rate - be,
        "roi": (net / stake) if stake else None,
        "fees": fees,
        "stake": stake,
        "avg_win": (sum(win_pnls) / len(win_pnls)) if win_pnls else None,
        "avg_loss": (sum(loss_pnls) / len(loss_pnls)) if loss_pnls else None,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
        "profit_factor": profit_factor,
        "profit_factor_infinite": profit_factor_infinite,
        "expectancy": (net / count) if count else None,
        "max_win": _extreme(ordered, "WIN", lambda rows: max(rows, key=lambda item: (item.pnl, item.settle))),
        "max_loss": _extreme(ordered, "LOSS", lambda rows: min(rows, key=lambda item: (item.pnl, -item.settle.timestamp()))),
        "max_drawdown": max_dd,
        "max_drawdown_pct": max_pct,
        "streak": {"count": streak_count, "result": streak_result, "label": streak_label(streak_count, streak_result)},
        "longest_win_streak": longest_win,
        "longest_loss_streak": longest_loss,
        "curve": curve,
        "drawdowns": downs,
    }


def _blank_bucket() -> dict:
    return {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0, "stake": 0.0, "fees": 0.0}


def _finish_rows(order: list[str], buckets: dict[str, dict], labels: dict[str, str] | None = None) -> list[dict]:
    rows = []
    for key in order:
        bucket = buckets.get(key) or _blank_bucket()
        count = bucket["trades"]
        rows.append({
            "key": key,
            "label": (labels or {}).get(key, key),
            "trades": count,
            "wins": bucket["wins"],
            "losses": bucket["losses"],
            "pnl": bucket["pnl"],
            "stake": bucket["stake"],
            "fees": bucket["fees"],
            "win_rate": (bucket["wins"] / count) if count else None,
            "avg_pnl": (bucket["pnl"] / count) if count else None,
        })
    return rows


def _add(buckets: dict[str, dict], key: str, trade: Trade) -> None:
    bucket = buckets.setdefault(key, _blank_bucket())
    bucket["trades"] += 1
    bucket["wins"] += trade.result == "WIN"
    bucket["losses"] += trade.result == "LOSS"
    bucket["pnl"] += trade.pnl or 0.0
    bucket["stake"] += trade.cost
    bucket["fees"] += trade.fee


def price_bucket(price: float | None) -> str:
    if price is None:
        return "unknown"
    if price < 0.30:
        return "< 0.30"
    if price < 0.40:
        return "0.30–0.40"
    if price < 0.50:
        return "0.40–0.50"
    if price < 0.55:
        return "0.50–0.55"
    if price < 0.60:
        return "0.55–0.60"
    if price <= 0.65:
        return "0.60–0.65"
    return "> 0.65"


def edge_bucket(edge: float | None) -> str:
    if edge is None:
        return "unknown"
    if edge < 0:
        return "< 0"
    if edge < 0.02:
        return "0–0.02"
    if edge < 0.05:
        return "0.02–0.05"
    if edge < 0.08:
        return "0.05–0.08"
    if edge < 0.12:
        return "0.08–0.12"
    return "≥ 0.12"


def fair_bucket(prob: float | None) -> str:
    if prob is None:
        return "unknown"
    if prob < 0.50:
        return "< 0.50"
    if prob < 0.55:
        return "0.50–0.55"
    if prob < 0.60:
        return "0.55–0.60"
    if prob < 0.70:
        return "0.60–0.70"
    if prob < 0.80:
        return "0.70–0.80"
    if prob < 0.90:
        return "0.80–0.90"
    return "0.90–1.00"


def tte_bucket(secs: float | None) -> str:
    if secs is None:
        return "unknown"
    if secs < 30:
        return "0–30s"
    if secs < 60:
        return "30–60s"
    if secs < 120:
        return "1–2m"
    if secs < 180:
        return "2–3m"
    if secs < 240:
        return "3–4m"
    return "4–5m"


def stake_bucket(cost: float | None, rungs: list[float]) -> str:
    if cost is None:
        return "unknown"
    for rung in rungs:
        if abs(cost - float(rung)) < 0.05:
            return f"${float(rung):.0f}"
    return "other"


def _when_for_clock(trade: Trade) -> datetime:
    return trade.entry or trade.settle


def hour_label(hour: int) -> str:
    suffix = "AM" if hour < 12 else "PM"
    shown = hour % 12 or 12
    return f"{shown} {suffix}"


def build_breakdowns(trades: list[Trade], rungs: list[float]) -> dict:
    groups = {
        "side": {}, "entry_price": {}, "edge": {}, "fair": {}, "time_to_expiry": {},
        "hour": {}, "weekday": {}, "stake_rung": {}, "mode": {},
    }
    for trade in trades:
        _add(groups["mode"], trade.mode if trade.mode in ("paper", "live", "unknown") else "unknown", trade)
        _add(groups["side"], trade.side or "—", trade)
        _add(groups["entry_price"], price_bucket(trade.ask), trade)
        _add(groups["edge"], edge_bucket(trade.edge), trade)
        _add(groups["fair"], fair_bucket(trade.fair), trade)
        _add(groups["time_to_expiry"], tte_bucket(trade.secs_left), trade)
        clock = _when_for_clock(trade).astimezone(ET)
        _add(groups["hour"], f"{clock.hour:02d}", trade)
        _add(groups["weekday"], WEEKDAYS[clock.weekday()], trade)
        _add(groups["stake_rung"], stake_bucket(trade.cost, rungs), trade)
    side_order = [key for key in ("Up", "Down") if key in groups["side"]]
    side_order += sorted(key for key in groups["side"] if key not in side_order)
    rung_order = [f"${float(rung):.0f}" for rung in rungs]
    for key in groups["stake_rung"]:
        if key not in rung_order:
            rung_order.append(key)
    hour_labels = {f"{hour:02d}": hour_label(hour) for hour in range(24)}
    fees = sum(trade.fee for trade in trades)
    stake = sum(trade.cost for trade in trades)
    shares = sum(trade.shares or 0.0 for trade in trades)
    by_side = _finish_rows(side_order, groups["side"])
    return {
        "side": by_side,
        "entry_price": _finish_rows(list(PRICE_LABELS), groups["entry_price"]),
        "edge": _finish_rows(list(EDGE_LABELS), groups["edge"]),
        "fair": _finish_rows(list(FAIR_LABELS), groups["fair"]),
        "time_to_expiry": _finish_rows(list(TTE_LABELS), groups["time_to_expiry"]),
        "hour": _finish_rows([f"{hour:02d}" for hour in range(24)], groups["hour"], hour_labels),
        "weekday": _finish_rows(list(WEEKDAYS), groups["weekday"]),
        "stake_rung": _finish_rows(rung_order, groups["stake_rung"]),
        "mode": _finish_rows(["paper", "live", "unknown"], groups["mode"]),
        "fees": {
            "total": fees,
            "average": (fees / len(trades)) if trades else None,
            "pct_of_stake": (fees / stake) if stake else None,
            "per_share": (fees / shares) if shares else None,
            "by_side": [{"key": row["key"], "label": row["label"], "fees": row["fees"], "trades": row["trades"], "stake": row["stake"]} for row in by_side],
        },
    }


def build_periods(trades: list[Trade], group: str, start: datetime | None, end: datetime | None) -> list[dict]:
    buckets: dict[str, dict] = {}
    for trade in trades:
        _add(buckets, period_key(trade.settle, group), trade)
    keys = _filled_keys(trades, group, start, end)
    for key in keys:
        buckets.setdefault(key, _blank_bucket())
    if not keys:
        keys = sorted(buckets)
    rows = []
    running = 0.0
    peak = 0.0
    for key in keys:
        bucket = buckets[key]
        running += bucket["pnl"]
        peak = max(peak, running)
        count = bucket["trades"]
        span_start, span_end = _period_span(key, group)
        rows.append({
            "key": key,
            "label": _period_label(key, group),
            "start": span_start,
            "end": span_end,
            "pnl": bucket["pnl"],
            "trades": count,
            "wins": bucket["wins"],
            "losses": bucket["losses"],
            "win_rate": (bucket["wins"] / count) if count else None,
            "stake": bucket["stake"],
            "fees": bucket["fees"],
            "cumulative": running,
            "drawdown": peak - running,
        })
    return rows


def build_daily(trades: list[Trade], start: datetime | None, end: datetime | None) -> list[dict]:
    buckets: dict[str, dict] = {}
    for trade in trades:
        _add(buckets, trade.settle.astimezone(ET).date().isoformat(), trade)
    if trades:
        first = start.astimezone(ET).date() if start else trades[0].settle.astimezone(ET).date()
        last_exclusive = end.astimezone(ET).date() if end else trades[-1].settle.astimezone(ET).date() + timedelta(days=1)
    elif start and end:
        first = start.astimezone(ET).date()
        last_exclusive = end.astimezone(ET).date()
    else:
        return []
    if (last_exclusive - first).days > 800:
        days = sorted(buckets)
    else:
        days = []
        cursor = first
        while cursor < last_exclusive:
            days.append(cursor.isoformat())
            cursor += timedelta(days=1)
    rows = []
    for day in days:
        bucket = buckets.get(day) or _blank_bucket()
        rows.append({"date": day, "pnl": bucket["pnl"], "trades": bucket["trades"], "fees": bucket["fees"], "stake": bucket["stake"]})
    return rows


def build_curve(trades: list[Trade]) -> list[dict]:
    ordered = sorted(trades, key=lambda item: (item.settle, item.id))
    curve, downs, _, _ = drawdown_curve([trade.pnl or 0.0 for trade in ordered])
    stake = 0.0
    points = []
    for trade, equity, down in zip(ordered, curve, downs):
        stake += trade.cost
        points.append({
            "t": _iso(trade.settle),
            "pnl": trade.pnl,
            "cumulative": equity,
            "drawdown": down,
            "stake": stake,
            "id": trade.id,
            "slug": trade.slug,
            "side": trade.side,
            "result": trade.result,
            "mode": trade.mode or "unknown",
        })
    return points


def _mode_slice(trades: list[Trade], mode: str, group: str, start: datetime | None, end: datetime | None) -> dict:
    """KPIs and series for one mode. Used by the paper-versus-live comparison."""
    chosen = [trade for trade in trades if mode_keeps(trade, mode)]
    kpis = build_kpis(chosen)
    kpis.pop("curve", None)
    kpis.pop("drawdowns", None)
    return {
        "kpis": kpis,
        "periods": build_periods(chosen, group, start, end),
        "daily": build_daily(chosen, start, end),
        "curve": build_curve(chosen),
    }


def trade_public(trade: Trade) -> dict:
    row = dict(trade.fields)
    row.update({
        "id": trade.id,
        "official": trade.official,
        "entry_et": _iso(trade.entry),
        "settle_et": _iso(trade.settle),
        "pnl": trade.pnl,
        "fee": trade.fee,
        "cost": trade.cost,
        "ask": trade.ask,
        "edge": trade.edge,
        "fair": trade.fair,
        "shares": trade.shares,
        "secs_left": trade.secs_left,
        "slug": trade.slug,
        "side": trade.side,
        "result": trade.result,
        "mode": trade.mode or "unknown",
    })
    return row


@dataclass
class Query:
    preset: str = "today"
    start: str | None = None
    end: str | None = None
    group: str = "day"
    q: str = ""
    sort: str = "settle_et"
    direction: str = "desc"
    page: int = 1
    page_size: int = 50
    side: str = ""
    result: str = ""
    official_only: bool = True
    mode: str = ""


def normalize_query(query: Query, now: datetime) -> tuple[datetime | None, datetime | None]:
    if query.preset not in PRESETS:
        raise ValueError(f"unknown range {query.preset}")
    if query.group not in GROUPS:
        raise ValueError(f"unknown grouping {query.group}")
    if query.direction not in ("asc", "desc"):
        raise ValueError("sort direction must be asc or desc")
    if query.page < 1:
        raise ValueError("page must be at least 1")
    if query.page_size < 1 or query.page_size > 500:
        raise ValueError("page size must be from 1 to 500")
    if query.sort not in _SORTS:
        raise ValueError(f"unknown sort {query.sort}")
    if (query.mode or "all") not in MODE_FILTERS:
        raise ValueError("mode must be all, paper, live, unknown, or compare")
    return range_bounds(query.preset, query.start, query.end, now)


def _sort_value(trade: Trade, name: str):
    if name in ("settle_et", "settle_time_la"):
        return trade.settle
    if name in ("entry_et", "entry_time_la"):
        return trade.entry or datetime.min.replace(tzinfo=ET)
    if name in ("pnl", "pnl_usd"):
        return trade.pnl if trade.pnl is not None else float("-inf")
    if name in ("fee", "fee_usd"):
        return trade.fee
    if name in ("cost", "cost_usd"):
        return trade.cost
    if name in ("ask", "ask_vwap"):
        return trade.ask if trade.ask is not None else float("-inf")
    if name == "best_ask":
        return _num(trade.fields.get("best_ask")) if trade.fields.get("best_ask") not in (None, "") else float("-inf")
    if name == "edge":
        return trade.edge if trade.edge is not None else float("-inf")
    if name in ("fair", "fair_prob"):
        return trade.fair if trade.fair is not None else float("-inf")
    if name == "shares":
        return trade.shares if trade.shares is not None else float("-inf")
    if name in ("secs_left", "secs_left_at_entry"):
        return trade.secs_left if trade.secs_left is not None else float("-inf")
    if name in NUMERIC_SORTS:
        number = _num(trade.fields.get(name))
        return number if number is not None else float("-inf")
    if name == "official":
        return trade.official
    return str(trade.fields.get(name, getattr(trade, name, "")) or "").lower()


_SORTS = {
    "settle_et", "settle_time_la", "entry_et", "entry_time_la", "slug", "side", "result", "mode",
    "pnl", "pnl_usd", "fee", "fee_usd", "cost", "cost_usd", "ask", "ask_vwap", "best_ask",
    "edge", "fair", "fair_prob", "shares", "secs_left", "secs_left_at_entry", "sigma_ann",
    "fee_per_share", "price_to_beat", "final_price", "settle_source", "partial", "official", "id",
}
MODE_FILTERS = {"all", "paper", "live", "unknown", "compare"}


def active_mode(mode: str | None) -> str:
    text = (mode or "all").strip().lower()
    return text or "all"


def mode_keeps(trade: Trade, mode: str | None) -> bool:
    """Whether a trade belongs in this filter. ``compare`` is paper and live."""
    chosen = active_mode(mode)
    label = trade.mode if trade.mode in ("paper", "live", "unknown") else "unknown"
    if chosen == "all":
        return True
    if chosen == "compare":
        return label in ("paper", "live")
    return label == chosen


def runtime_trade_mode(state: dict | None) -> str:
    """Page default: the bot's current mode, or all when the state file has none.

    ``live_blocked`` counts as live. The API still treats a missing ``mode``
    query as all so a caller sees every row until it asks for a filter.
    """
    if not isinstance(state, dict):
        return "all"
    text = str(state.get("mode") or "").strip().lower()
    if text == "paper":
        return "paper"
    if text.startswith("live"):
        return "live"
    return "all"


def filter_explorer(trades: list[Trade], query: Query, start: datetime | None, end: datetime | None) -> list[Trade]:
    needle = query.q.strip().lower()
    kept = []
    for trade in trades:
        if query.official_only and not trade.official:
            continue
        if not in_bounds(trade.settle, start, end):
            continue
        if query.side and trade.side != query.side:
            continue
        if query.result and trade.result != query.result:
            continue
        if not mode_keeps(trade, query.mode):
            continue
        if needle and needle not in trade.slug.lower():
            continue
        kept.append(trade)
    reverse = query.direction == "desc"
    kept.sort(key=lambda trade: (_sort_value(trade, query.sort), trade.id), reverse=reverse)
    return kept


def trades_csv(trades: list[Trade], columns: list[str]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for trade in trades:
        writer.writerow({name: trade.fields.get(name, "") for name in columns})
    return buffer.getvalue()


def _round_public(obj):
    if isinstance(obj, float):
        return round(obj, 6)
    if isinstance(obj, dict):
        return {key: _round_public(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_round_public(value) for value in obj]
    return obj


def _bounds_dates(start: datetime | None, end: datetime | None) -> tuple[str | None, str | None]:
    if start is None or end is None:
        return None, None
    end_inclusive = (end.astimezone(ET) - timedelta(microseconds=1)).date()
    return start.astimezone(ET).date().isoformat(), end_inclusive.isoformat()


def price_bucket_of_ask(price: float | None) -> str:
    return price_bucket(price)


def unrealized_from_state(state: dict | None, mode: str | None = "all") -> tuple[float | None, int, int, list[dict]]:
    """Same mark rule as the PnL chart: a bid on the current slug, or an explicit mark."""
    if not state:
        return None, 0, 0, []
    evaluation = state.get("eval") or {}
    slug = evaluation.get("slug")
    sides = evaluation.get("sides") or {}
    total = 0.0
    marked = 0
    unmarked = 0
    rows = []
    for position in state.get("open_positions") or []:
        if not isinstance(position, dict):
            continue
        mark = None
        if position.get("slug") == slug:
            side = sides.get(position.get("side")) or {}
            if isinstance(side, dict):
                mark = side.get("bid")
        if mark is None:
            mark = position.get("mark")
        shares = _num(position.get("shares"))
        price = _num(mark)
        cost = _num(position.get("cost_usd")) or 0.0
        fee = _num(position.get("fee_usd")) or 0.0
        row_mode = settlement.stored_mode(position)
        chosen = active_mode(mode)
        in_filter = chosen == "all" or (chosen == "compare" and row_mode in ("paper", "live")) or row_mode == chosen
        unrealized = None
        if in_filter and (shares is None or price is None):
            unmarked += 1
        elif in_filter:
            unrealized = shares * price - cost - fee
            total += unrealized
            marked += 1
        rows.append({
            "slug": position.get("slug") or "",
            "side": position.get("side") or "",
            "mode": row_mode,
            "shares": shares,
            "ask_vwap": _num(position.get("ask_vwap")),
            "fee_usd": fee,
            "fair_prob": _num(position.get("fair_prob")),
            "edge": _num(position.get("edge")),
            "cost_usd": cost,
            "entry_et": _iso(parse_dt(position.get("entry_time_la"))),
            "mark": price,
            "unrealized": unrealized,
        })
    if marked == 0:
        return None, 0, unmarked, rows
    return total, marked, unmarked, rows


def _side_rows(evaluation: dict) -> list[dict]:
    sides = evaluation.get("sides") or {}
    if not isinstance(sides, dict):
        return []
    rows = []
    for name, detail in sides.items():
        if not isinstance(detail, dict):
            continue
        rows.append({
            "side": name,
            "fair": _num(detail.get("fair")),
            "bid": _num(detail.get("bid")),
            "ask": _num(detail.get("ask")),
            "ask_size": _num(detail.get("ask_size")),
            "fee_ps": _num(detail.get("fee_ps")),
            "edge": _num(detail.get("edge")),
            "book_age": _num(detail.get("book_age")),
            "status": detail.get("status") or "—",
        })
    return rows


def _blocked_text(evaluation: dict) -> str:
    blocked = evaluation.get("blocked")
    if isinstance(blocked, list):
        text = ", ".join(str(item) for item in blocked if item)
    elif blocked:
        text = str(blocked)
    else:
        text = str(evaluation.get("status") or "")
    return text or "—"


def live_view(state: dict | None, *, exists: bool, age_s: float | None, error: str = "", using_last_good: bool = False,
              ladder_start: dict | None = None, config: dict | None = None, extra_secrets=()) -> dict:
    """The fields ``view.py`` prints, plus ladder status. Secret keys are removed."""
    public_state = redact_public(state, extra_secrets) if isinstance(state, dict) else None
    cfg = config or {}
    ladder_cfg = (cfg.get("ladder") or {}) if isinstance(cfg, dict) else {}
    if not isinstance(public_state, dict):
        return redact_public({
            "ok": True,
            "missing": not exists,
            "error": error or ("state file is missing" if not exists else ""),
            "fresh": False,
            "stale_reason": "state file is missing" if not exists else (error or "state file has not been read"),
            "using_last_good": using_last_good,
            "age_s": age_s,
            "orders": "not sent",
            "ladder_enabled": bool(ladder_cfg.get("enabled")),
            "ladder": None,
            "ladder_start": redact_public(ladder_start, extra_secrets) if isinstance(ladder_start, dict) else None,
            "sides": [],
            "open_positions": [],
            "open_intents": [],
        }, extra_secrets)
    evaluation = public_state.get("eval") if isinstance(public_state.get("eval"), dict) else {}
    age = age_s
    stale = age is None or age > STALE_AFTER_S
    reason = ""
    if error:
        stale = True
        reason = error
    elif age is None:
        reason = "state file has not been read"
    elif stale:
        reason = f"state file age {age:.0f}s"
    unrealized, marked, unmarked, positions = unrealized_from_state(public_state)
    ladder_state = public_state.get("ladder") if isinstance(public_state.get("ladder"), dict) else None
    intents = public_state.get("open_intents") if isinstance(public_state.get("open_intents"), list) else []
    payload = {
        "ok": True,
        "missing": False,
        "error": error or None,
        "using_last_good": using_last_good,
        "slug": evaluation.get("slug") or "—",
        "secs_left": _num(evaluation.get("secs_left")),
        "spot": _num(evaluation.get("spot")),
        "twap": _num(evaluation.get("twap")),
        "price_to_beat": _num(evaluation.get("K")),
        "sigma_ann": _num(evaluation.get("sigma_ann")),
        "sigma_src": public_state.get("sigma_src"),
        "model": evaluation.get("method") or "—",
        "feed_source": public_state.get("feed_source") or "—",
        "feed_status": public_state.get("feed_status") or "—",
        "feed_lag": _num(evaluation.get("feed_lag")),
        "feed_age_s": _num(public_state.get("feed_age_s")),
        "blocked": _blocked_text(evaluation),
        "status": evaluation.get("status"),
        "mode": public_state.get("mode") or "paper",
        "live_reason": public_state.get("live_reason") or "",
        "kill": bool(public_state.get("kill")),
        "updated_la": public_state.get("updated_la") or "",
        "updated_et": _iso(parse_dt(public_state.get("updated_la"))),
        "clock": view.clock_text(str(public_state.get("updated_la") or "")),
        "age_s": None if age is None else round(age, 3),
        "fresh": not stale,
        "stale_reason": reason,
        "pid": public_state.get("pid"),
        "uptime_s": public_state.get("uptime_s"),
        "reported_pnl": _num(public_state.get("realized_pnl")),
        "reported_trades": public_state.get("n_trades"),
        "reported_wins": public_state.get("n_wins"),
        "markets": public_state.get("markets") if isinstance(public_state.get("markets"), list) else [],
        "sides": _side_rows(evaluation),
        "open_positions": positions,
        "open_intents": redact_public(intents),
        "unrealized": unrealized,
        "marked_positions": marked,
        "unmarked_positions": unmarked,
        "ladder_enabled": bool(ladder_cfg.get("enabled")) or ladder_state is not None,
        "ladder": redact_public(ladder_state, extra_secrets) if ladder_state else None,
        "ladder_start": redact_public(ladder_start, extra_secrets) if isinstance(ladder_start, dict) else None,
        "orders": "not sent",
    }
    return redact_public(payload, extra_secrets)


def compact_skip(row: dict, source: str) -> dict | None:
    if not isinstance(row, dict):
        return None
    if source == "events.jsonl":
        kind = row.get("type")
        event = row.get("event")
        if not (kind == "skip" or event == "skip" or (kind == "ladder" and (row.get("reasons") or row.get("reason")))):
            return None
    reasons = skip_report.reasons_of(row)
    if not reasons:
        return None
    ask = row.get("ask")
    if ask is None:
        ask = row.get("best_ask")
    return {
        "ts": str(row.get("ts_la") or row.get("ts") or ""),
        "reasons": reasons,
        "slug": str(row.get("slug") or ""),
        "side": str(row.get("side") or ""),
        "ask": _num(ask),
        "edge": _num(row.get("edge")),
        "source": source,
    }


def summarize_skips(records: list[dict], start: datetime | None, end: datetime | None) -> dict:
    counts: dict[str, int] = {}
    by_source: dict[str, int] = {}
    by_side: dict[str, int] = {}
    by_day: dict[str, int] = {}
    matched = 0
    undated = 0
    for record in records:
        moment = parse_dt(record.get("ts"))
        if moment is None:
            undated += 1
            if start is not None or end is not None:
                continue
        elif not in_bounds(moment, start, end):
            continue
        matched += 1
        for reason in record.get("reasons") or []:
            counts[str(reason)] = counts.get(str(reason), 0) + 1
        source = str(record.get("source") or "")
        by_source[source] = by_source.get(source, 0) + 1
        side = str(record.get("side") or "—") or "—"
        by_side[side] = by_side.get(side, 0) + 1
        if moment is not None:
            day = moment.astimezone(ET).date().isoformat()
            by_day[day] = by_day.get(day, 0) + 1
    for code in skip_report.ALWAYS:
        counts.setdefault(code, 0)
    ordered_keys = list(skip_report.ALWAYS) + sorted(
        (key for key in counts if key not in skip_report.ALWAYS),
        key=lambda key: (-counts[key], key),
    )
    return {
        "lines": matched,
        "undated": undated,
        "counts": counts,
        "reasons": [{"reason": key, "count": counts[key]} for key in ordered_keys],
        "by_source": [{"source": key, "count": value} for key, value in sorted(by_source.items())],
        "by_side": [{"side": key, "count": value} for key, value in sorted(by_side.items())],
        "by_day": [{"date": key, "count": by_day[key]} for key in sorted(by_day)],
        "orders": "not sent",
    }


class _ParsedCache:
    def __init__(self):
        self.key = None
        self.data = None
        self.error = ""
        self.missing = True
        self.using_last_good = False

    def load(self, path: Path, parser, empty, sleep=time.sleep):
        if not path.exists():
            self.key = None
            self.data = empty()
            self.error = ""
            self.missing = True
            self.using_last_good = False
            return self.data
        try:
            stat = path.stat()
        except OSError as exc:
            self.error = type(exc).__name__
            self.missing = False
            self.using_last_good = self.data is not None
            if self.data is None:
                self.data = empty()
            return self.data
        key = (getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)), stat.st_size)
        if key == self.key and self.data is not None and not self.missing:
            self.using_last_good = False
            self.error = ""
            return self.data
        try:
            raw = read_bytes(path, sleep=sleep)
            self.data = parser(raw)
            self.key = key
            self.error = ""
            self.missing = False
            self.using_last_good = False
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, csv.Error, tomllib.TOMLDecodeError) as exc:
            self.error = type(exc).__name__
            self.missing = False
            self.using_last_good = self.data is not None
            if self.data is None:
                self.data = empty()
        return self.data


class _JsonlTail:
    """Append-only JSONL reader. A partial last line is held until the newline arrives."""

    def __init__(self):
        self.offset = 0
        self.size = -1
        self.mtime_ns = None
        self.inode = None
        self.pending = b""
        self.skips: list[dict] = []
        self.day_types: dict[str, dict[str, int]] = {}
        self.anomalies: list[dict] = []
        self.secrets: set[str] = set()
        self.missing = True
        self.error = ""
        self.lines = 0

    def _reset(self) -> None:
        self.offset = 0
        self.pending = b""
        self.skips = []
        self.day_types = {}
        self.anomalies = []
        self.secrets = set()
        self.lines = 0

    def refresh(self, path: Path, source: str, sleep=time.sleep) -> None:
        if not path.exists():
            self._reset()
            self.size = -1
            self.mtime_ns = None
            self.inode = None
            self.missing = True
            self.error = ""
            return
        try:
            stat = path.stat()
        except OSError as exc:
            self.error = type(exc).__name__
            self.missing = False
            return
        inode = getattr(stat, "st_ino", None)
        mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))
        if inode != self.inode or stat.st_size < self.offset or (self.mtime_ns is not None and mtime_ns < self.mtime_ns):
            self._reset()
            self.mtime_ns = None
            self.size = -1
        if mtime_ns == self.mtime_ns and stat.st_size == self.size and not self.missing and inode == self.inode:
            return
        try:
            blob = read_bytes(path, sleep=sleep)
        except OSError as exc:
            self.error = type(exc).__name__
            self.missing = False
            return
        if blob[:3] == b"\xef\xbb\xbf" and self.offset == 0:
            chunk = blob[3:]
        else:
            chunk = blob[self.offset:]
        data = self.pending + chunk
        parts = data.split(b"\n")
        if data.endswith(b"\n"):
            complete = parts[:-1]
            self.pending = b""
        else:
            complete = parts[:-1]
            self.pending = parts[-1]
        # The incomplete tail is kept in memory. The next read continues after it.
        self.offset = len(blob)
        self.size = stat.st_size
        self.mtime_ns = mtime_ns
        self.inode = inode
        self.missing = False
        self.error = ""
        for raw in complete:
            line = raw.strip()
            if not line:
                continue
            self.lines += 1
            try:
                row = json.loads(line.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(row, dict):
                continue
            self.secrets.update(secret for secret in secret_values(row) if secret)
            if source == "events.jsonl":
                self._note_event(row)
            skip = compact_skip(row, source)
            if skip is not None:
                self.skips.append(skip)

    def _note_event(self, row: dict) -> None:
        kind = str(row.get("type") or "unknown")
        if kind == "anomaly":
            label = f"anomaly:{row.get('kind') or 'unknown'}"
        elif kind.endswith("_error"):
            label = kind
        else:
            label = kind
        moment = parse_dt(row.get("ts_la") or row.get("ts"))
        day = moment.astimezone(ET).date().isoformat() if moment else ""
        bucket = self.day_types.setdefault(day, {})
        bucket[label] = bucket.get(label, 0) + 1
        if kind == "anomaly" or kind.endswith("_error"):
            self.anomalies.append({
                "ts": str(row.get("ts_la") or ""),
                "type": label,
                "slug": str(row.get("slug") or ""),
            })
            if len(self.anomalies) > 200:
                self.anomalies = self.anomalies[-200:]


def _event_types(day_types: dict[str, dict[str, int]], start: datetime | None, end: datetime | None) -> list[dict]:
    totals: dict[str, int] = {}
    for day, counts in day_types.items():
        if day:
            try:
                parsed = date.fromisoformat(day)
            except ValueError:
                continue
            moment = day_start(parsed)
            if not in_bounds(moment, start, end):
                continue
        elif start is not None or end is not None:
            continue
        for label, count in counts.items():
            totals[label] = totals.get(label, 0) + count
    return [{"type": key, "count": totals[key]} for key in sorted(totals, key=lambda item: (-totals[item], item))]


def _anomalies_in_range(rows: list[dict], start: datetime | None, end: datetime | None) -> list[dict]:
    kept = []
    for row in rows:
        moment = parse_dt(row.get("ts"))
        if moment is None:
            if start is None and end is None:
                kept.append(row)
            continue
        if in_bounds(moment, start, end):
            kept.append(row)
    return kept[-50:]


class Store:
    """Caches each log by mtime. Safe to call from the dashboard's request threads."""

    def __init__(self, root: Path, sleep=time.sleep):
        self.root = Path(root)
        self.sleep = sleep
        self._lock = threading.Lock()
        self._config = _ParsedCache()
        self._trades = _ParsedCache()
        self._state = _ParsedCache()
        self._ladder = _ParsedCache()
        self._events = _JsonlTail()
        self._skips = _JsonlTail()
        self._raw_config: dict = {}

    def _paths(self) -> dict[str, Path]:
        app = self._raw_config.get("app") if isinstance(self._raw_config.get("app"), dict) else {}
        raw = str((app or {}).get("log_dir") or "logs")
        log_dir = Path(raw)
        if not log_dir.is_absolute():
            log_dir = self.root / log_dir
        return {
            "config": self.root / "config.toml",
            "trades": log_dir / "trades.csv",
            "state": log_dir / "state.json",
            "events": log_dir / "events.jsonl",
            "skips": log_dir / "events" / "skips.jsonl",
            "ladder_start": log_dir / "ladder_start.json",
        }

    def _refresh(self) -> dict[str, Path]:
        config_path = self.root / "config.toml"

        def parse_config(raw: bytes) -> dict:
            loaded = tomllib.loads(raw.decode("utf-8-sig"))
            if not isinstance(loaded, dict):
                raise ValueError("config is not a table")
            return loaded

        self._config.load(config_path, parse_config, dict, sleep=self.sleep)
        self._raw_config = self._config.data if isinstance(self._config.data, dict) else {}
        paths = self._paths()

        def parse_csv(raw: bytes) -> ParsedTrades:
            return parse_trades(raw.decode("utf-8-sig"))

        def parse_json(raw: bytes):
            loaded = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(loaded, dict):
                raise ValueError("not_object")
            return loaded

        self._trades.load(paths["trades"], parse_csv, ParsedTrades, sleep=self.sleep)
        self._state.load(paths["state"], parse_json, lambda: None, sleep=self.sleep)
        self._ladder.load(paths["ladder_start"], parse_json, lambda: None, sleep=self.sleep)
        self._events.refresh(paths["events"], "events.jsonl", sleep=self.sleep)
        self._skips.refresh(paths["skips"], "skips.jsonl", sleep=self.sleep)
        return paths

    def _file_status(self, paths: dict[str, Path]) -> dict:
        caches = {
            "config": self._config,
            "trades_csv": self._trades,
            "state_json": self._state,
            "events_jsonl": self._events,
            "skips_jsonl": self._skips,
            "ladder_start": self._ladder,
        }
        path_keys = {
            "config": "config",
            "trades_csv": "trades",
            "state_json": "state",
            "events_jsonl": "events",
            "skips_jsonl": "skips",
            "ladder_start": "ladder_start",
        }
        status = {}
        for name, cache in caches.items():
            path = paths[path_keys[name]]
            try:
                rel = str(path.relative_to(self.root))
            except ValueError:
                rel = path.name
            info = {
                "path": rel.replace("\\", "/"),
                "exists": not cache.missing,
                "error": cache.error or None,
                "using_last_good": bool(getattr(cache, "using_last_good", False)),
            }
            if path.exists():
                try:
                    stat = path.stat()
                    info["bytes"] = stat.st_size
                    info["exists"] = True
                except OSError as exc:
                    info["error"] = type(exc).__name__
            status[name] = info
        return status

    def _rungs(self) -> list[float]:
        ladder_cfg = self._raw_config.get("ladder") if isinstance(self._raw_config.get("ladder"), dict) else {}
        raw = ladder_cfg.get("rungs") if isinstance(ladder_cfg, dict) else None
        if isinstance(raw, list) and raw:
            try:
                return sorted(float(item) for item in raw)
            except (TypeError, ValueError):
                pass
        return [float(item) for item in ladder.DEFAULTS["rungs"]]

    def _known_secrets(self) -> list[str]:
        """Secret-key values from every log this process has loaded, so a copy in another field is redacted."""
        found: list[str] = []
        for blob in (self._raw_config, self._state.data, self._ladder.data):
            found.extend(secret_values(blob if isinstance(blob, dict) else {}))
        found.extend(self._events.secrets)
        found.extend(self._skips.secrets)
        return found

    def _emit(self, obj, secrets: list[str]):
        return _round_public(redact_public(obj, secrets))

    def _now(self, now: datetime | None) -> datetime:
        if now is None:
            return datetime.now(ET)
        if now.tzinfo is None:
            return now.replace(tzinfo=ET)
        return now.astimezone(ET)

    def meta(self, now: datetime | None = None) -> dict:
        with self._lock:
            paths = self._refresh()
            files = self._file_status(paths)
            secrets = self._known_secrets()
            config = public_config(self._raw_config)
            state = self._state.data if isinstance(self._state.data, dict) else None
        moment = self._now(now)
        return self._emit({
            "ok": True,
            "orders": "not sent",
            "display_timezone": "America/New_York",
            "now_et": _iso(moment),
            "config": config,
            "files": files,
            "presets": list(PRESETS),
            "groups": list(GROUPS),
            "modes": ["all", "paper", "live", "unknown", "compare"],
            "default_mode": runtime_trade_mode(state),
        }, secrets)

    def live(self, now: datetime | None = None) -> dict:
        moment = self._now(now)
        with self._lock:
            paths = self._refresh()
            state = self._state.data if isinstance(self._state.data, dict) else None
            exists = not self._state.missing
            error = self._state.error
            using_last_good = self._state.using_last_good
            ladder_start = self._ladder.data if isinstance(self._ladder.data, dict) else None
            config = public_config(self._raw_config)
            secrets = self._known_secrets()
            age = None
            state_path = paths["state"]
            if state_path.exists():
                try:
                    age = moment.timestamp() - state_path.stat().st_mtime
                except OSError:
                    age = None
        payload = live_view(
            state, exists=exists, age_s=age, error=error, using_last_good=using_last_good,
            ladder_start=ladder_start, config=config, extra_secrets=secrets,
        )
        payload["now_et"] = _iso(moment)
        return self._emit(payload, secrets)

    def analytics(self, query: Query | None = None, now: datetime | None = None) -> dict:
        query = query or Query()
        moment = self._now(now)
        with self._lock:
            self._refresh()
            start, end = normalize_query(query, moment)
            parsed = self._trades.data if isinstance(self._trades.data, ParsedTrades) else ParsedTrades()
            files = self._file_status(self._paths())
            rungs = self._rungs()
            state = self._state.data if isinstance(self._state.data, dict) else None
            official = official_trades(parsed.trades)
            secrets = self._known_secrets()
        in_range = select_trades(official, start, end)
        chosen = [trade for trade in in_range if mode_keeps(trade, query.mode)]
        unrealized, marked, unmarked, _positions = unrealized_from_state(state, query.mode)
        kpis = build_kpis(chosen)
        kpis.pop("curve", None)
        kpis.pop("drawdowns", None)
        kpis["unrealized"] = unrealized
        kpis["marked_positions"] = marked
        kpis["unmarked_positions"] = unmarked
        start_text, end_text = _bounds_dates(start, end)
        mode_counts = {"paper": 0, "live": 0, "unknown": 0}
        for trade in in_range:
            label = trade.mode if trade.mode in mode_counts else "unknown"
            mode_counts[label] += 1
        comparison = None
        if active_mode(query.mode) == "compare":
            comparison = {
                "paper": _mode_slice(in_range, "paper", query.group, start, end),
                "live": _mode_slice(in_range, "live", query.group, start, end),
            }
        return self._emit({
            "ok": True,
            "orders": "not sent",
            "timezone": "America/New_York",
            "preset": query.preset,
            "group": query.group,
            "mode": active_mode(query.mode),
            "start": start_text,
            "end": end_text,
            "files": files,
            "kpis": kpis,
            "periods": build_periods(chosen, query.group, start, end),
            "daily": build_daily(chosen, start, end),
            "curve": build_curve(chosen),
            "breakdowns": build_breakdowns(chosen, rungs),
            "mode_counts": mode_counts,
            "unknown_in_range": mode_counts["unknown"],
            "comparison": comparison,
            "generated_at": _iso(moment),
        }, secrets)

    def trades(self, query: Query | None = None, now: datetime | None = None) -> dict:
        query = query or Query()
        moment = self._now(now)
        with self._lock:
            self._refresh()
            parsed = self._trades.data if isinstance(self._trades.data, ParsedTrades) else ParsedTrades()
            start, end = normalize_query(query, moment)
            rows = filter_explorer(parsed.trades, query, start, end)
            columns = list(parsed.columns)
            files = self._file_status(self._paths())
            secrets = self._known_secrets()
        total = len(rows)
        begin = (query.page - 1) * query.page_size
        page = rows[begin:begin + query.page_size]
        pages = max(1, math.ceil(total / query.page_size)) if query.page_size else 1
        start_text, end_text = _bounds_dates(start, end)
        return self._emit({
            "ok": True,
            "orders": "not sent",
            "timezone": "America/New_York",
            "preset": query.preset,
            "mode": active_mode(query.mode),
            "start": start_text,
            "end": end_text,
            "total": total,
            "page": query.page,
            "page_size": query.page_size,
            "pages": pages,
            "columns": columns,
            "files": files,
            "trades": [trade_public(trade) for trade in page],
        }, secrets)

    def export_csv(self, query: Query | None = None, now: datetime | None = None) -> str:
        query = query or Query()
        moment = self._now(now)
        with self._lock:
            self._refresh()
            parsed = self._trades.data if isinstance(self._trades.data, ParsedTrades) else ParsedTrades()
            start, end = normalize_query(query, moment)
            rows = filter_explorer(parsed.trades, query, start, end)
            columns = list(parsed.columns)
            secrets = self._known_secrets()
        return persist.redact_text(trades_csv(rows, columns), secrets)

    def skips(self, query: Query | None = None, now: datetime | None = None) -> dict:
        query = query or Query(preset="all")
        moment = self._now(now)
        with self._lock:
            self._refresh()
            start, end = normalize_query(query, moment)
            records = list(self._events.skips) + list(self._skips.skips)
            day_types = {day: dict(counts) for day, counts in self._events.day_types.items()}
            anomalies = list(self._events.anomalies)
            files = self._file_status(self._paths())
            event_lines = self._events.lines
            skip_lines = self._skips.lines
            secrets = self._known_secrets()
        summary = summarize_skips(records, start, end)
        start_text, end_text = _bounds_dates(start, end)
        summary.update({
            "ok": True,
            "timezone": "America/New_York",
            "preset": query.preset,
            "start": start_text,
            "end": end_text,
            "files": files,
            "event_lines": event_lines,
            "skip_file_lines": skip_lines,
            "event_types": _event_types(day_types, start, end),
            "anomalies": _anomalies_in_range(anomalies, start, end),
            "generated_at": _iso(moment),
        })
        return self._emit(summary, secrets)
