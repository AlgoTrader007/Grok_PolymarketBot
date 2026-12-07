"""Official settlement and restart restore.

A position stays open until Gamma reports an official Up/Down result.
A missing close, a feed-only TWAP, or an UNKNOWN row is not a loss.
"""
from __future__ import annotations

import csv
import json
import logging
import sqlite3
from pathlib import Path

OFFICIAL_SOURCES = {"gamma_official", "gamma_outcome_prices", "gamma_final_price"}
# ``mode`` is last so an old file can gain the column without reordering the rest.
# New rows must set it to paper or live. ``unknown`` is only for legacy rows.
CSV_FIELDS = [
    "entry_time_la", "settle_time_la", "slug", "side", "ask_vwap", "best_ask", "fee_usd", "fee_per_share",
    "fair_prob", "edge", "shares", "cost_usd", "price_to_beat", "final_price", "result", "pnl_usd",
    "settle_source", "secs_left_at_entry", "sigma_ann", "partial", "mode",
]
MODES = ("paper", "live", "unknown")
# Log record types. A paper type is written only on the path that does not send an order.
PAPER_LOG_TYPES = frozenset({"paper_entry", "paper_settle"})
# A live type is a fill only when it also carries an exchange id. An intent alone is not.
LIVE_LOG_TYPES = frozenset({"live_entry", "live_settle", "live_submit"})
# Columns paper rows never receive. ``intent_id`` is set only when a live fill is locked in.
EXCHANGE_ID_FIELDS = ("order_id", "tx_hash", "transaction_hash", "intent_id")


def cell_text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def normalize_mode(value) -> str | None:
    """Return paper, live, or unknown. Any other value, including blank, is None."""
    text = cell_text(value).lower()
    if text in MODES:
        return text
    return None


def stored_mode(row: dict | None) -> str:
    """Mode to show. A missing or unrecognized value is unknown, never paper."""
    if not isinstance(row, dict):
        return "unknown"
    return normalize_mode(row.get("mode")) or "unknown"


def exchange_marker(row: dict | None) -> bool:
    """True when the row has an id that the paper path does not write."""
    if not isinstance(row, dict):
        return False
    return any(cell_text(row.get(name)) for name in EXCHANGE_ID_FIELDS)


def classify_legacy_mode(row: dict | None, evidence: dict | None = None) -> str:
    """Label one legacy row. This does not default a blank row to paper.

    Live, and only when that evidence is not also contradicted by a paper log:
    a non-empty ``order_id``, ``tx_hash``, ``transaction_hash``, or ``intent_id``
    on the row or on a matched record, or evidence ``exchange_id`` / ``live_order``.
    ``intent_id`` is set only by ``record_position_from_intent`` after a live fill.
    Paper rows never receive those fields.

    Paper, and only when there is no live marker above: a matching ``paper_entry``
    or ``paper_settle`` (evidence ``paper``, or ``type`` on this record).

    Unknown: no evidence either way, a live log type with no exchange id (the
    order may never have been placed), or both a paper log and a live marker.
    An explicit ``paper`` or ``live`` on the row is kept when it does not
    conflict with the other side. ``unknown`` is not a positive label here;
    callers that must leave a stored unknown alone use ``mode_for_stored_row``.
    """
    row = row or {}
    evidence = evidence or {}
    kind = cell_text(row.get("type")).lower()
    paper_log = bool(evidence.get("paper")) or kind in PAPER_LOG_TYPES
    live_marker = exchange_marker(row) or bool(evidence.get("exchange_id")) or bool(evidence.get("live_order"))
    if kind in LIVE_LOG_TYPES and not exchange_marker(row) and not evidence.get("exchange_id") and not evidence.get("live_order"):
        live_marker = False
    explicit = normalize_mode(row.get("mode"))
    if explicit == "live" and paper_log:
        return "unknown"
    if explicit == "paper" and live_marker:
        return "unknown"
    if explicit in ("paper", "live"):
        return explicit
    if live_marker and paper_log:
        return "unknown"
    if live_marker:
        return "live"
    if paper_log:
        return "paper"
    return "unknown"


def mode_for_stored_row(row: dict | None, evidence: dict | None = None) -> str:
    """Migration label. paper, live, and unknown already stored are left as they are.

    Only a blank or unrecognized mode is classified. The correction CLI is what
    changes a stored label.
    """
    explicit = normalize_mode((row or {}).get("mode"))
    if explicit in MODES:
        return explicit
    return classify_legacy_mode(row, evidence)


def mode_for_new_row(row: dict | None) -> str:
    """Mode to persist for a row the process is writing now.

    paper or live already on the row is kept. Otherwise the legacy rule runs.
    It returns live when an exchange id is present and unknown when nothing
    identifies the row. It does not substitute paper.
    """
    explicit = normalize_mode((row or {}).get("mode"))
    if explicit in ("paper", "live"):
        return explicit
    classified = classify_legacy_mode(row)
    if classified == "paper":
        return "paper"
    if classified == "live":
        return "live"
    return "unknown"


def official_outcome(closed, outcome_prices, meta) -> tuple[str | None, str]:
    """Return (Up|Down|None, reason). Conflicting official fields stay unresolved."""
    from_prices = None
    prices = outcome_prices
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except json.JSONDecodeError:
            prices = None
    if closed and isinstance(prices, (list, tuple)) and len(prices) >= 2:
        try:
            nums = [float(x) for x in prices[:2]]
        except (TypeError, ValueError):
            nums = []
        if len(nums) == 2 and max(nums) > 0.99:
            if nums[0] > 0.5 and nums[1] < 0.5:
                from_prices = "Up"
            elif nums[1] > 0.5 and nums[0] < 0.5:
                from_prices = "Down"
    from_meta = None
    meta = meta or {}
    final_price = meta.get("finalPrice")
    price_to_beat = meta.get("priceToBeat")
    if final_price is not None and price_to_beat is not None and str(final_price) != "" and str(price_to_beat) != "":
        try:
            from_meta = "Up" if float(final_price) >= float(price_to_beat) else "Down"
        except (TypeError, ValueError):
            from_meta = None
    if from_prices and from_meta and from_prices != from_meta:
        return None, "official_conflict"
    if from_prices and from_meta:
        return from_prices, "gamma_official"
    if from_prices:
        return from_prices, "gamma_outcome_prices"
    if from_meta:
        return from_meta, "gamma_final_price"
    return None, "unresolved"


def settlement_pnl(position: dict, outcome: str | None) -> dict | None:
    """PnL for an official outcome. None means the position stays open and unrealized."""
    if outcome not in ("Up", "Down"):
        return None
    shares = float(position.get("shares") or 0)
    cost = float(position.get("cost_usd") or 0)
    fee = float(position.get("fee_usd") or 0)
    win = outcome == position.get("side")
    pnl = (shares if win else 0.0) - cost - fee
    return {
        "result": "WIN" if win else "LOSS",
        "pnl_usd": round(pnl, 4),
        "win": win,
    }


def position_key(row: dict) -> tuple:
    return (row.get("slug"), row.get("side"), row.get("entry_ts") or row.get("entry_time_la"))


def row_is_official(row: dict) -> bool:
    return row.get("result") in ("WIN", "LOSS") and row.get("settle_source") in OFFICIAL_SOURCES


def start_from_slug(slug: str | None) -> int | None:
    if not slug or not str(slug).startswith("btc-updown-5m-"):
        return None
    try:
        return int(str(slug).rsplit("-", 1)[-1])
    except ValueError:
        return None


def _csv_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _jsonl(path: Path):
    if not path.exists():
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def restore_from_logs(log_dir: str | Path) -> dict:
    """Rebuild open positions and realized PnL.

    Official WIN/LOSS rows count. UNKNOWN rows and feed-only settlements do not,
    and those entries are returned as still open so an official result can be retried.
    There is no age cutoff.
    """
    log_dir = Path(log_dir)
    official_keys = set()
    realized = 0.0
    n_trades = 0
    n_wins = 0
    csv_open = {}
    for row in _csv_rows(log_dir / "trades.csv"):
        key = position_key(row)
        if row_is_official(row):
            official_keys.add(key)
            try:
                realized += float(row.get("pnl_usd") or 0)
            except (TypeError, ValueError):
                pass
            n_trades += 1
            n_wins += row.get("result") == "WIN"
            csv_open.pop(key, None)
        else:
            if key not in official_keys:
                csv_open[key] = row
    entries = {}
    for record in _jsonl(log_dir / "trades.jsonl"):
        kind = record.get("type")
        key = position_key(record)
        if kind in ("paper_entry", "live_entry"):
            entries[key] = record
        elif kind in ("paper_settle", "live_settle") and row_is_official(record):
            official_keys.add(key)
    positions = []
    seen = set()
    for key, record in entries.items():
        if key in official_keys or key in seen:
            continue
        seen.add(key)
        positions.append(_position_from_record(record))
    for key, row in csv_open.items():
        if key in official_keys or key in seen:
            continue
        seen.add(key)
        positions.append(_position_from_record(row))
    return {
        "positions": positions,
        "realized": round(realized, 4),
        "n_trades": n_trades,
        "n_wins": n_wins,
    }


def _position_from_record(record: dict) -> dict:
    start = record.get("start")
    if start is None:
        start = start_from_slug(record.get("slug"))
    end = record.get("end")
    if end is None and start is not None:
        end = int(start) + 300
    position = {k: v for k, v in record.items() if k not in ("type", "ts", "ts_la")}
    position["start"] = int(start) if start is not None else None
    position["end"] = int(end) if end is not None else None
    position["settlement"] = "unresolved"
    # Keep a stored paper/live label. A blank mode is classified from this record
    # (paper_entry, or an exchange id). It is not assumed to be paper.
    if normalize_mode(position.get("mode")) not in ("paper", "live"):
        position["mode"] = classify_legacy_mode(record)
    for name in ("shares", "cost_usd", "fee_usd", "ask_vwap", "fair_prob", "edge"):
        if position.get(name) not in (None, ""):
            try:
                position[name] = float(position[name])
            except (TypeError, ValueError):
                pass
    return position


def append_csv(path: str | Path, row: dict) -> bool:
    """Append one official settlement. Returns False when that key was already official.

    The written row always has ``mode`` set to paper, live, or unknown. A live
    fill keeps live. A row with no mode and no exchange id is unknown, not paper.
    The same row is mirrored into ``trades.db`` beside the CSV.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # An old file has no mode column. Add it before appending so the header matches.
    if path.exists():
        import trade_store
        trade_store.ensure_csv_mode_column(path)
    existing = _csv_rows(path)
    key = position_key(row)
    duplicate = any(position_key(item) == key and row_is_official(item) for item in existing)
    outgoing = {name: row.get(name) for name in CSV_FIELDS}
    outgoing["mode"] = mode_for_new_row(row)
    if not duplicate:
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
            if new:
                writer.writeheader()
            writer.writerow(outgoing)
    try:
        import trade_store
        mirrored = dict(outgoing)
        for extra in ("order_id", "tx_hash", "transaction_hash", "entry_ts", "intent_id"):
            if row.get(extra) not in (None, ""):
                mirrored[extra] = row.get(extra)
        trade_store.upsert_settlement(path.parent, mirrored)
    except (OSError, sqlite3.Error):
        # The CSV row is the ledger the ladder reads. A database lock is retried
        # on the next startup import. It must not drop the settlement.
        logging.getLogger("trade_store").exception("could not mirror a settlement into trades.db")
    return not duplicate
