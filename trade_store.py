"""SQLite ledger for paper and live trades.

``logs/trades.csv`` remains the settlement file the ladder and the reports
read. ``logs/trades.db`` stores the same rows with a ``mode`` column that is
constrained to ``paper``, ``live``, or ``unknown``. The bot opens this file on
startup and migrates an existing database. Nothing here sends an order.

A new trade is inserted with the mode the caller passes. There is no default
that turns a live fill into a paper row. ``unknown`` is written only for a
legacy row the backfill cannot prove.
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import time
from pathlib import Path

import persist
import settlement

DB_NAME = "trades.db"
SCHEMA_VERSION = "1"

TRADE_COLUMNS = (
    "entry_time_la", "settle_time_la", "slug", "side", "ask_vwap", "best_ask",
    "fee_usd", "fee_per_share", "fair_prob", "edge", "shares", "cost_usd",
    "price_to_beat", "final_price", "result", "pnl_usd", "settle_source",
    "secs_left_at_entry", "sigma_ann", "partial", "entry_ts", "order_id", "tx_hash",
)

_TRADES_DDL = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY,
    entry_time_la TEXT NOT NULL DEFAULT '',
    settle_time_la TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL DEFAULT '',
    side TEXT NOT NULL DEFAULT '',
    ask_vwap TEXT NOT NULL DEFAULT '',
    best_ask TEXT NOT NULL DEFAULT '',
    fee_usd TEXT NOT NULL DEFAULT '',
    fee_per_share TEXT NOT NULL DEFAULT '',
    fair_prob TEXT NOT NULL DEFAULT '',
    edge TEXT NOT NULL DEFAULT '',
    shares TEXT NOT NULL DEFAULT '',
    cost_usd TEXT NOT NULL DEFAULT '',
    price_to_beat TEXT NOT NULL DEFAULT '',
    final_price TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    pnl_usd TEXT NOT NULL DEFAULT '',
    settle_source TEXT NOT NULL DEFAULT '',
    secs_left_at_entry TEXT NOT NULL DEFAULT '',
    sigma_ann TEXT NOT NULL DEFAULT '',
    partial TEXT NOT NULL DEFAULT '',
    entry_ts TEXT NOT NULL DEFAULT '',
    order_id TEXT NOT NULL DEFAULT '',
    tx_hash TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL CHECK (mode IN ('paper', 'live', 'unknown')),
    UNIQUE (slug, side, entry_time_la, entry_ts)
)
"""

_POSITIONS_DDL = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL DEFAULT '',
    side TEXT NOT NULL DEFAULT '',
    entry_time_la TEXT NOT NULL DEFAULT '',
    entry_ts TEXT NOT NULL DEFAULT '',
    order_id TEXT NOT NULL DEFAULT '',
    tx_hash TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    mode TEXT NOT NULL CHECK (mode IN ('paper', 'live', 'unknown')),
    UNIQUE (slug, side, entry_time_la, entry_ts)
)
"""

_META_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""


def db_path(log_dir: str | Path) -> Path:
    return Path(log_dir) / DB_NAME


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [str(row[1]) for row in rows]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    found = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return found is not None


def _cell(row: dict, name: str) -> str:
    if name == "tx_hash":
        value = row.get("tx_hash")
        if value in (None, ""):
            value = row.get("transaction_hash")
        return settlement.cell_text(value)
    if name == "entry_ts":
        return settlement.cell_text(row.get("entry_ts"))
    return settlement.cell_text(row.get(name))


def _trade_values(row: dict, mode: str) -> dict:
    if mode not in settlement.MODES:
        raise ValueError("mode must be paper, live, or unknown")
    values = {name: _cell(row, name) for name in TRADE_COLUMNS}
    values["mode"] = mode
    return values


def migrate(conn: sqlite3.Connection) -> dict:
    """Create or upgrade the schema. Safe to call on every open.

    An existing ``trades`` or ``positions`` table without ``mode`` is rebuilt.
    Each copied row is labeled by ``settlement.mode_for_stored_row``. A new
    table does not default ``mode`` to paper: the column is ``NOT NULL`` with
    a check and no default, so an insert has to name the mode.
    """
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(_META_DDL)
    rebuilt = []
    if not _table_exists(conn, "trades"):
        conn.execute(_TRADES_DDL)
    elif "mode" not in _columns(conn, "trades"):
        _rebuild_trades(conn)
        rebuilt.append("trades")
    if not _table_exists(conn, "positions"):
        conn.execute(_POSITIONS_DDL)
    elif "mode" not in _columns(conn, "positions"):
        _rebuild_positions(conn)
        rebuilt.append("positions")
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES ('version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )
    conn.execute("PRAGMA foreign_keys=ON")
    return {"rebuilt": rebuilt, "version": SCHEMA_VERSION}


def _rebuild_trades(conn: sqlite3.Connection) -> None:
    cols = _columns(conn, "trades")
    conn.execute("ALTER TABLE trades RENAME TO trades_legacy")
    conn.execute(_TRADES_DDL)
    rows = conn.execute("SELECT * FROM trades_legacy").fetchall()
    for raw in rows:
        record = {name: raw[name] for name in raw.keys()}
        mode = settlement.mode_for_stored_row(record)
        values = _trade_values(record, mode)
        _insert_trade(conn, values)
    conn.execute("DROP TABLE trades_legacy")


def _rebuild_positions(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE positions RENAME TO positions_legacy")
    conn.execute(_POSITIONS_DDL)
    rows = conn.execute("SELECT * FROM positions_legacy").fetchall()
    for raw in rows:
        record = {name: raw[name] for name in raw.keys()}
        mode = settlement.mode_for_stored_row(record)
        _insert_position(conn, record, mode)
    conn.execute("DROP TABLE positions_legacy")


def _insert_trade(conn: sqlite3.Connection, values: dict) -> int:
    names = list(TRADE_COLUMNS) + ["mode"]
    placeholders = ", ".join("?" for _ in names)
    columns = ", ".join(names)
    cursor = conn.execute(
        f"INSERT INTO trades ({columns}) VALUES ({placeholders})",
        [values[name] for name in names],
    )
    return int(cursor.lastrowid or 0)


def _upsert_trade(conn: sqlite3.Connection, values: dict) -> None:
    """Insert a settlement. A stored paper or live mode is not replaced by unknown.

    A new paper or live write does replace unknown, and it replaces the other
    economics columns (result, pnl) from the settlement that just happened.
    """
    names = list(TRADE_COLUMNS) + ["mode"]
    placeholders = ", ".join("?" for _ in names)
    columns = ", ".join(names)
    assignments = ", ".join(
        f"{name} = excluded.{name}" for name in TRADE_COLUMNS
    )
    conn.execute(
        f"INSERT INTO trades ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(slug, side, entry_time_la, entry_ts) DO UPDATE SET {assignments}, "
        "mode = CASE "
        "WHEN trades.mode IN ('paper', 'live') AND excluded.mode = 'unknown' THEN trades.mode "
        "ELSE excluded.mode END",
        [values[name] for name in names],
    )


def _insert_position(conn: sqlite3.Connection, row: dict, mode: str) -> None:
    if mode not in settlement.MODES:
        raise ValueError("mode must be paper, live, or unknown")
    payload = row.get("payload")
    if not isinstance(payload, str):
        payload = json.dumps(row, default=str, separators=(",", ":"))
    conn.execute(
        "INSERT INTO positions (slug, side, entry_time_la, entry_ts, order_id, tx_hash, payload, mode) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(slug, side, entry_time_la, entry_ts) DO UPDATE SET "
        "order_id = excluded.order_id, tx_hash = excluded.tx_hash, payload = excluded.payload, "
        "mode = excluded.mode",
        (
            _cell(row, "slug"),
            _cell(row, "side"),
            _cell(row, "entry_time_la"),
            _cell(row, "entry_ts"),
            _cell(row, "order_id"),
            _cell(row, "tx_hash"),
            payload,
            mode,
        ),
    )


def insert_trade(db: str | Path, row: dict, mode: str) -> int:
    """Insert one new trade. ``mode`` must be paper or live. There is no default."""
    if mode not in ("paper", "live"):
        raise ValueError("a new trade must be recorded as 'paper' or 'live'")
    path = Path(db)
    conn = connect(path)
    try:
        migrate(conn)
        rowid = _insert_trade(conn, _trade_values(row, mode))
        conn.commit()
        return rowid
    finally:
        conn.close()


def _open(log_dir: str | Path) -> sqlite3.Connection:
    conn = connect(db_path(log_dir))
    migrate(conn)
    return conn


def upsert_settlement(log_dir: str | Path, row: dict) -> bool:
    """Mirror one CSV settlement. The row's mode is paper, live, or unknown."""
    mode = settlement.mode_for_new_row(row)
    conn = _open(log_dir)
    try:
        _upsert_trade(conn, _trade_values(row, mode))
        conn.commit()
        return True
    finally:
        conn.close()


def upsert_position(log_dir: str | Path, position: dict) -> None:
    """Store an open position with the mode already on that position.

    ``record_paper`` sets paper and ``record_position_from_intent`` sets live
    before this runs. A missing mode is classified and is not assumed to be paper.
    """
    explicit = settlement.normalize_mode(position.get("mode"))
    if explicit in settlement.MODES:
        mode = explicit
    else:
        mode = settlement.classify_legacy_mode(position)
        if mode not in settlement.MODES:
            mode = "unknown"
    conn = _open(log_dir)
    try:
        _insert_position(conn, position, mode)
        conn.commit()
    finally:
        conn.close()


def delete_position(log_dir: str | Path, position: dict) -> None:
    conn = _open(log_dir)
    try:
        conn.execute(
            "DELETE FROM positions WHERE slug = ? AND side = ? AND entry_time_la = ? AND entry_ts = ?",
            (
                _cell(position, "slug"),
                _cell(position, "side"),
                _cell(position, "entry_time_la"),
                _cell(position, "entry_ts"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def row_key(row: dict) -> tuple[str, str, str]:
    return (
        settlement.cell_text(row.get("slug")),
        settlement.cell_text(row.get("side")),
        settlement.cell_text(row.get("entry_time_la")),
    )


def load_evidence(log_dir: str | Path) -> dict[tuple[str, str, str], dict]:
    """Join ``trades.jsonl`` and ``execution_state.json`` onto CSV keys.

    A key is ``(slug, side, entry_time_la)``. ``paper`` is a paper_entry or
    paper_settle. ``exchange_id`` / ``live_order`` is an order id, tx hash, or
    intent id on a live log line, a filled intent, or a position.
    """
    log_dir = Path(log_dir)
    found: dict[tuple[str, str, str], dict] = {}

    def slot(key: tuple[str, str, str]) -> dict:
        return found.setdefault(key, {"paper": False, "exchange_id": False, "live_order": False})

    jsonl = log_dir / "trades.jsonl"
    if jsonl.exists():
        with jsonl.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                key = row_key(record)
                if not key[0] or not key[2]:
                    continue
                kind = settlement.cell_text(record.get("type")).lower()
                bucket = slot(key)
                if kind in settlement.PAPER_LOG_TYPES:
                    bucket["paper"] = True
                if settlement.exchange_marker(record):
                    bucket["exchange_id"] = True
                    if kind in settlement.LIVE_LOG_TYPES or kind == "":
                        bucket["live_order"] = True
                    if kind in settlement.LIVE_LOG_TYPES:
                        bucket["live_order"] = True
    state_path = log_dir / "execution_state.json"
    state = persist.read_json(state_path, default=None)
    if isinstance(state, dict):
        for position in state.get("positions") or []:
            if not isinstance(position, dict):
                continue
            key = row_key(position)
            if not key[0]:
                continue
            bucket = slot(key)
            if settlement.normalize_mode(position.get("mode")) == "paper" and not settlement.exchange_marker(position):
                bucket["paper"] = True
            if settlement.exchange_marker(position):
                bucket["exchange_id"] = True
                bucket["live_order"] = True
        for intent in state.get("intents") or []:
            if not isinstance(intent, dict):
                continue
            if settlement.cell_text(intent.get("status")) not in {"filled", "partial"}:
                continue
            if not settlement.exchange_marker(intent):
                continue
            key = row_key(intent)
            if not key[0]:
                continue
            bucket = slot(key)
            bucket["exchange_id"] = True
            bucket["live_order"] = True
    return found


def _rewrite_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".mode.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({name: row.get(name, "") for name in fieldnames})
        handle.flush()
        os.fsync(handle.fileno())
    delay = 0.02
    last = None
    for attempt in range(8):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:
            last = exc
            if not persist.replace_is_locked(exc) or attempt == 7:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.25)
    if last is not None:
        raise last


def ensure_csv_mode_column(path: str | Path, evidence: dict | None = None) -> int:
    """Add ``mode`` to an existing CSV. Returns how many cells changed.

    A stored paper, live, or unknown value is kept. A blank cell is classified
    from ``evidence`` when that map is passed, otherwise from the row alone.
    """
    path = Path(path)
    if not path.exists():
        return 0
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        raw_rows = []
        for row in reader:
            if not isinstance(row, dict):
                continue
            # DictReader puts overflow columns under None. Drop that key.
            raw_rows.append({key: value for key, value in row.items() if key})
    if not fieldnames and not raw_rows:
        return 0
    if evidence is None and path.parent.joinpath("trades.jsonl").exists():
        evidence = load_evidence(path.parent)
    evidence = evidence or {}
    changed = 0
    rows = []
    for row in raw_rows:
        current = settlement.normalize_mode(row.get("mode"))
        wanted = settlement.mode_for_stored_row(row, evidence.get(row_key(row)))
        if current != wanted:
            changed += 1
            row["mode"] = wanted
        elif current is None:
            row["mode"] = wanted
            changed += 1
        else:
            row["mode"] = current
        rows.append(row)
    header = [name for name in fieldnames if name != "mode"]
    for name in settlement.CSV_FIELDS:
        if name != "mode" and name not in header:
            header.append(name)
    # Keep any extra columns the file already had, then put mode last.
    for name in fieldnames:
        if name not in header and name != "mode":
            header.append(name)
    header.append("mode")
    needs_header = fieldnames != header
    if changed or needs_header:
        _rewrite_csv(path, header, rows)
    return changed


def _import_csv(conn: sqlite3.Connection, path: Path) -> dict:
    """Insert CSV rows that are not already in the database. Do not replace a stored mode."""
    counts = {"imported": 0, "paper": 0, "live": 0, "unknown": 0}
    if not path.exists():
        return counts
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if not isinstance(row, dict):
                continue
            mode = settlement.stored_mode(row)
            counts[mode] = counts.get(mode, 0) + 1
            before = conn.total_changes
            _upsert_trade(conn, _trade_values(row, mode))
            # ON CONFLICT still counts as a change. Count inserts by looking up.
            if conn.total_changes > before:
                counts["imported"] += 1
    return counts


def stamp_positions(log_dir: str | Path, positions: list[dict]) -> int:
    """Fill a blank mode on open positions. Stored paper, live, and unknown stay."""
    evidence = load_evidence(log_dir)
    changed = 0
    for position in positions:
        if not isinstance(position, dict):
            continue
        explicit = settlement.normalize_mode(position.get("mode"))
        if explicit in settlement.MODES:
            upsert_position(log_dir, position)
            continue
        mode = settlement.classify_legacy_mode(position, evidence.get(row_key(position)))
        position["mode"] = mode
        changed += 1
        upsert_position(log_dir, position)
    return changed


def migrate_log_dir(log_dir: str | Path) -> dict:
    """Startup migration. Idempotent. Does not send an order.

    Creates ``trades.db``, upgrades an old schema, backfills a blank ``mode``
    on ``trades.csv``, and imports those rows. Labels already set to paper,
    live, or unknown are not rewritten.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    evidence = load_evidence(log_dir)
    csv_path = log_dir / "trades.csv"
    csv_changed = ensure_csv_mode_column(csv_path, evidence) if csv_path.exists() else 0
    conn = connect(db_path(log_dir))
    try:
        schema = migrate(conn)
        imported = _import_csv(conn, csv_path)
        state = persist.read_json(log_dir / "execution_state.json", default=None)
        positions = 0
        if isinstance(state, dict):
            for position in state.get("positions") or []:
                if not isinstance(position, dict):
                    continue
                mode = settlement.mode_for_stored_row(position, evidence.get(row_key(position)))
                _insert_position(conn, position, mode)
                positions += 1
        conn.commit()
    finally:
        conn.close()
    summary = {
        "db": str(db_path(log_dir)),
        "rebuilt": schema["rebuilt"],
        "csv_changed": csv_changed,
        "imported": imported["imported"],
        "paper": imported["paper"],
        "live": imported["live"],
        "unknown": imported["unknown"],
        "positions": positions,
        "orders": "not sent",
    }
    return summary


def list_trades(log_dir: str | Path) -> list[dict]:
    conn = _open(log_dir)
    try:
        rows = conn.execute(
            "SELECT id, slug, side, entry_time_la, entry_ts, result, pnl_usd, order_id, tx_hash, mode "
            "FROM trades ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def set_trade_mode(log_dir: str | Path, row_id: int, mode: str) -> None:
    """Force one stored mode. Used by the correction CLI, not by order entry."""
    if mode not in settlement.MODES:
        raise ValueError("mode must be paper, live, or unknown")
    conn = _open(log_dir)
    try:
        found = conn.execute("SELECT id FROM trades WHERE id = ?", (int(row_id),)).fetchone()
        if found is None:
            raise LookupError(f"no trade id {row_id}")
        conn.execute("UPDATE trades SET mode = ? WHERE id = ?", (mode, int(row_id)))
        conn.commit()
    finally:
        conn.close()


def apply_csv_mode(path: str | Path, updates: dict[tuple[str, str, str], str]) -> int:
    """Set ``mode`` on CSV rows whose (slug, side, entry_time_la) is in ``updates``."""
    path = Path(path)
    if not path.exists() or not updates:
        return 0
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        rows = []
        for row in reader:
            if isinstance(row, dict):
                rows.append({key: value for key, value in row.items() if key})
    if "mode" not in fieldnames:
        fieldnames.append("mode")
    changed = 0
    for row in rows:
        key = row_key(row)
        if key in updates:
            wanted = updates[key]
            if row.get("mode") != wanted:
                row["mode"] = wanted
                changed += 1
    if changed:
        _rewrite_csv(path, fieldnames, rows)
    return changed
