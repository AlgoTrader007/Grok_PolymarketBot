#!/usr/bin/env python3
"""Correct the mode on legacy trade rows.

Dry-run is the default. Nothing is written unless you pass --apply.
This does not read .env and does not send an order.

From the checkout on Windows:

  .\\.venv\\Scripts\\python.exe tools\\set_trade_mode.py --mode paper --before 2026-12-01
  .\\.venv\\Scripts\\python.exe tools\\set_trade_mode.py --mode paper --before 2026-12-01 --apply
  .\\.venv\\Scripts\\python.exe tools\\set_trade_mode.py --mode live --ids 4,5 --apply

--before is exclusive and --after is inclusive. A date without a time is
midnight America/New_York (Eastern Time). --ids accepts database ids and
slug|side|entry_time_la keys. At least one of --before, --after, or --ids
is required, so a run cannot relabel every row by accident.

The same change is written to logs/trades.db and logs/trades.csv. A later
bot start does not overwrite a paper, live, or unknown label this script set.
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import trade_store
import settlement

ET = ZoneInfo("America/New_York")


def parse_when(text: str) -> datetime:
    raw = text.strip()
    if len(raw) == 10:
        day = date.fromisoformat(raw)
        return datetime(day.year, day.month, day.day, tzinfo=ET)
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ET)
    return parsed.astimezone(ET)


def show_et(text: str) -> str:
    raw = settlement.cell_text(text)
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ET)
    return parsed.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S ET")


def entry_instant(text: str) -> datetime | None:
    raw = settlement.cell_text(text)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ET)
    return parsed.astimezone(ET)


def parse_ids(text: str) -> tuple[set[int], set[tuple[str, str, str]]]:
    ids: set[int] = set()
    keys: set[tuple[str, str, str]] = set()
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        if "|" in item:
            bits = item.split("|")
            if len(bits) != 3 or not all(bits):
                raise SystemExit("each --ids key must be slug|side|entry_time_la")
            keys.add((bits[0], bits[1], bits[2]))
            continue
        try:
            ids.add(int(item))
        except ValueError as exc:
            raise SystemExit(f"--ids value {item!r} is not an integer id or slug|side|entry_time_la") from exc
    return ids, keys


def preview_rows(log_dir: Path) -> list[dict]:
    """Rows a dry-run can show without writing the CSV or the database.

    When ``trades.db`` already has a ``mode`` column, those stored labels are
    what ``--apply`` would change. Otherwise the CSV is classified in memory.
    Blank cells are shown with the backfill label, and the file is left as it is.
    """
    path = trade_store.db_path(log_dir)
    if path.exists():
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            found = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trades'"
            ).fetchone()
            if found is not None:
                columns = [row[1] for row in conn.execute("PRAGMA table_info(trades)")]
                if "mode" in columns:
                    fetched = conn.execute(
                        "SELECT id, slug, side, entry_time_la, entry_ts, result, pnl_usd, "
                        "order_id, tx_hash, mode FROM trades ORDER BY id"
                    ).fetchall()
                    return [
                        {
                            "id": row[0], "slug": row[1], "side": row[2], "entry_time_la": row[3],
                            "entry_ts": row[4], "result": row[5], "pnl_usd": row[6],
                            "order_id": row[7], "tx_hash": row[8], "mode": row[9],
                        }
                        for row in fetched
                    ]
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    csv_path = log_dir / "trades.csv"
    if not csv_path.exists():
        return []
    evidence = trade_store.load_evidence(log_dir)
    rows = []
    with csv_path.open(newline="", encoding="utf-8-sig") as handle:
        for index, row in enumerate(csv.DictReader(handle), start=1):
            if not isinstance(row, dict):
                continue
            rows.append({
                "id": index,
                "slug": row.get("slug") or "",
                "side": row.get("side") or "",
                "entry_time_la": row.get("entry_time_la") or "",
                "mode": settlement.mode_for_stored_row(row, evidence.get(trade_store.row_key(row))),
            })
    return rows


def select_rows(rows: list[dict], *, before: datetime | None, after: datetime | None,
                ids: set[int], keys: set[tuple[str, str, str]]) -> list[dict]:
    chosen = []
    for row in rows:
        if ids or keys:
            key = (row.get("slug") or "", row.get("side") or "", row.get("entry_time_la") or "")
            if int(row["id"]) not in ids and key not in keys:
                continue
        instant = entry_instant(row.get("entry_time_la") or "")
        if before is not None:
            if instant is None or instant >= before:
                continue
        if after is not None:
            if instant is None or instant < after:
                continue
        chosen.append(row)
    return chosen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Correct legacy trade modes. Dry-run unless --apply. Does not trade.")
    parser.add_argument("--mode", required=True, choices=("paper", "live", "unknown"))
    parser.add_argument("--before", default=None, help="Entry time strictly before this ET date or timestamp.")
    parser.add_argument("--after", default=None, help="Entry time at or after this ET date or timestamp.")
    parser.add_argument("--ids", default=None, help="Comma-separated database ids or slug|side|entry_time_la keys.")
    parser.add_argument("--log-dir", default=str(ROOT / "logs"), help="Directory that holds trades.csv and trades.db.")
    parser.add_argument("--apply", action="store_true", help="Write the change. Without this flag, nothing is written.")
    args = parser.parse_args(argv)
    if not args.before and not args.after and not args.ids:
        print("Pass --before, --after, or --ids. Refusing to relabel every row.", file=sys.stderr)
        return 2
    try:
        before = parse_when(args.before) if args.before else None
        after = parse_when(args.after) if args.after else None
    except ValueError:
        print("Times must be YYYY-MM-DD or an ISO timestamp.", file=sys.stderr)
        return 2
    ids: set[int] = set()
    keys: set[tuple[str, str, str]] = set()
    if args.ids:
        ids, keys = parse_ids(args.ids)
    log_dir = Path(args.log_dir)
    if args.apply:
        trade_store.migrate_log_dir(log_dir)
        rows = trade_store.list_trades(log_dir)
    else:
        rows = preview_rows(log_dir)
    matched = select_rows(rows, before=before, after=after, ids=ids, keys=keys)
    changing = [row for row in matched if row.get("mode") != args.mode]
    print(f"mode -> {args.mode}")
    print(f"matched {len(matched)} row(s); {len(changing)} would change; {len(matched) - len(changing)} already {args.mode}.")
    print("entry times below are America/New_York (Eastern Time).")
    if not matched:
        print("no rows matched")
    for row in matched:
        mark = "keep" if row.get("mode") == args.mode else "change"
        print(
            f"{mark:6} id={row['id']}  {show_et(row.get('entry_time_la') or '')}  "
            f"{row.get('slug')}  {row.get('side')}  {row.get('mode')} -> {args.mode}"
        )
    if not args.apply:
        print("dry-run: no rows written. Pass --apply to update trades.db and trades.csv.")
        return 0
    updates: dict[tuple[str, str, str], str] = {}
    for row in changing:
        trade_store.set_trade_mode(log_dir, int(row["id"]), args.mode)
        updates[(row.get("slug") or "", row.get("side") or "", row.get("entry_time_la") or "")] = args.mode
    written = trade_store.apply_csv_mode(log_dir / "trades.csv", updates)
    print(f"applied {len(changing)} row(s) in {log_dir / 'trades.db'} and {written} CSV row(s).")
    print("orders: not sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
