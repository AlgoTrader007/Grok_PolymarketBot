"""Compounded profits ladder with adaptive risk.

The stake for each new entry comes from the bankroll, not from a fixed number,
and only when ``[ladder] enabled`` is true. While it is off, bot.py keeps
using ``size_usd``.

    bankroll = start_bankroll + realized PnL of official WIN/LOSS rows in
               logs/trades.csv entered at or after the ladder start time

Official means ``settlement.row_is_official``: result WIN or LOSS and a Gamma
``settle_source``. A feed-only or UNKNOWN row is not a settlement.

The stake is the highest rung whose bankroll threshold (rung / risk) the
bankroll has reached. It steps up as profits compound and steps back down when
the bankroll falls below a rung. It never exceeds ``max_stake_usd`` and never
exceeds the bankroll.

The ladder adapts on the last ``window_trades`` settlements:

* edge gone (mean return per $1 <= 0) or win rate below ``probation_win_rate``
  -> probation: minimum stake only, until the window recovers
* win rate below ``target_win_rate`` -> half risk
* risk is also capped at ``kelly_fraction`` x the Kelly fraction measured on the
  window
* drawdown from the bankroll peak >= ``dd_half`` -> half risk; >= ``dd_probation``
  -> probation

Until ``warmup_trades`` settlements exist since the start, the stake stays at
the minimum (still subject to the bankroll and ``max_stake_usd`` caps).

The bankroll uses official rows whose ``mode`` is the process mode: paper
uses paper rows, and live (including ``live_blocked``) uses live rows. A row
with no mode, or mode ``unknown``, is excluded from both bankrolls. That
exclusion is counted on the decision as ``unknown_excluded`` and written into
the ladder reason list, which ``bot.py`` appends to ``logs/events.jsonl``.

Nothing here sends orders. The open-cost cap is not raised: bot.py clamps a
stake that does not fit under ``max_open_cost_usd`` and the gates still
require the book to fill the whole stake.
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
from datetime import datetime

import persist
import settlement

log = logging.getLogger("ladder")

DEFAULTS = {
    "enabled": False,
    "start_bankroll": 2000.0,
    "risk_pct": 0.03,
    "rungs": [15, 20, 25, 30, 40, 50, 60, 75, 100, 125, 150, 200, 250],
    "window_trades": 50,
    "warmup_trades": 30,
    "target_win_rate": 0.70,
    "probation_win_rate": 0.66,
    "kelly_fraction": 0.25,
    "dd_half": 0.20,
    "dd_probation": 0.30,
    "max_stake_usd": 250.0,
    "start_time": "",
}


def settings(cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    out.update(cfg or {})
    out["rungs"] = sorted(float(x) for x in out["rungs"])
    for key in ("start_bankroll", "risk_pct", "target_win_rate", "probation_win_rate",
                "kelly_fraction", "dd_half", "dd_probation", "max_stake_usd"):
        out[key] = float(out[key])
    for key in ("window_trades", "warmup_trades"):
        out[key] = int(out[key])
    out["enabled"] = bool(out["enabled"])
    if out["max_stake_usd"] < 0:
        out["max_stake_usd"] = 0.0
    return out


def _parse_ts(text: str) -> float | None:
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def rung_stake(bankroll: float, risk: float, rungs: list[float]) -> float:
    """Highest rung whose bankroll threshold (stake / risk) is reached; minimum rung otherwise."""
    stake = rungs[0]
    if risk <= 0:
        return stake
    for value in rungs:
        if bankroll >= value / risk:
            stake = value
    return stake


def window_stats(rows: list[dict]) -> dict:
    """Win rate, mean return per $1 staked, and Kelly fraction over settled rows."""
    rets = []
    wins = 0
    for row in rows:
        cost = float(row["cost_usd"])
        if cost <= 0:
            continue
        rets.append(float(row["pnl_usd"]) / cost)
        wins += row["result"] == "WIN"
    n = len(rets)
    if n == 0:
        return {"n": 0, "win_rate": None, "mean_ret": None, "kelly": None}
    mean = sum(rets) / n
    second = sum(r * r for r in rets) / n
    kelly = mean / second if second > 0 else 0.0
    return {"n": n, "win_rate": wins / n, "mean_ret": mean, "kelly": kelly}


def decide(rows: list[dict], cfg: dict) -> dict:
    """Pure decision from settled rows (oldest first). Returns stake and the reasons."""
    bankroll = cfg["start_bankroll"]
    peak = bankroll
    for row in rows:
        bankroll += float(row["pnl_usd"])
        peak = max(peak, bankroll)
    drawdown = 0.0 if peak <= 0 else max(0.0, 1.0 - bankroll / peak)
    stats = window_stats(rows[-cfg["window_trades"]:])
    rungs = cfg["rungs"]
    risk = cfg["risk_pct"]
    reasons = []
    state = "normal"

    if len(rows) < cfg["warmup_trades"]:
        state = "warmup"
        reasons.append(f"warmup {len(rows)}/{cfg['warmup_trades']} settled trades")
    else:
        wr, mean_ret, kelly = stats["win_rate"], stats["mean_ret"], stats["kelly"]
        if mean_ret is not None and mean_ret <= 0:
            state = "probation"
            reasons.append(f"no edge in last {stats['n']} (mean return {mean_ret:.3f} per $1)")
        elif wr is not None and wr < cfg["probation_win_rate"]:
            state = "probation"
            reasons.append(f"win rate {wr:.1%} < {cfg['probation_win_rate']:.0%} over last {stats['n']}")
        else:
            if wr is not None and wr < cfg["target_win_rate"]:
                risk /= 2
                state = "reduced"
                reasons.append(f"win rate {wr:.1%} < target {cfg['target_win_rate']:.0%}: half risk")
            if kelly is not None and kelly > 0:
                kelly_cap = cfg["kelly_fraction"] * kelly
                if kelly_cap < risk:
                    risk = kelly_cap
                    state = "reduced"
                    reasons.append(f"risk capped at {cfg['kelly_fraction']:.2f} Kelly = {kelly_cap:.2%}")
        if state != "probation":
            if drawdown >= cfg["dd_probation"]:
                state = "probation"
                reasons.append(f"drawdown {drawdown:.1%} >= {cfg['dd_probation']:.0%}")
            elif drawdown >= cfg["dd_half"]:
                risk /= 2
                state = "reduced"
                reasons.append(f"drawdown {drawdown:.1%} >= {cfg['dd_half']:.0%}: half risk")

    if state in ("warmup", "probation"):
        stake = rungs[0]
        risk_used = 0.0
    else:
        stake = rung_stake(bankroll, risk, rungs)
        risk_used = risk
    # Never stake more than is left, and never above the hard cap.
    stake = min(stake, max(0.0, math.floor(bankroll)))
    hard = float(cfg["max_stake_usd"])
    if stake > hard:
        stake = hard
        reasons.append(f"stake capped at max_stake_usd {hard:.0f}")
    return {
        "stake_usd": float(stake),
        "state": state,
        "reasons": reasons,
        "bankroll": round(bankroll, 2),
        "peak": round(peak, 2),
        "drawdown": round(drawdown, 4),
        "risk_used": round(risk_used, 5),
        "settled_since_start": len(rows),
        "window": {k: (None if v is None else round(v, 4)) for k, v in stats.items()},
    }


def _account_mode(mode: str | None) -> str | None:
    """Map a process mode to the row mode it should count. ``live_blocked`` is live."""
    text = str(mode or "").strip().lower()
    if text == "paper":
        return "paper"
    if text.startswith("live"):
        return "live"
    return None


def _row_counts_for_mode(row: dict, mode: str | None) -> bool:
    """Count a row only for its own mode. ``unknown`` and a blank mode are out.

    When ``mode`` is omitted, paper and live rows both count and unknown rows
    still do not. ``live_blocked`` counts as live.
    """
    raw = settlement.normalize_mode(row.get("mode"))
    if raw not in ("paper", "live"):
        return False
    want = _account_mode(mode)
    if want is None:
        return True
    return raw == want


class Ladder:
    """Reads trades.csv when it changes and keeps the current decision."""

    def __init__(self, cfg: dict | None, log_dir: str):
        self.cfg = settings(cfg)
        self.log_dir = log_dir
        self.csv_path = os.path.join(log_dir, "trades.csv")
        self.start_ts = self._start_ts()
        self._mtime = None
        self._mode = None
        self._loaded = False
        self.current = decide([], self.cfg)

    def _start_ts(self) -> float:
        explicit = _parse_ts(self.cfg["start_time"]) if self.cfg["start_time"] else None
        if explicit is not None:
            return explicit
        path = os.path.join(self.log_dir, "ladder_start.json")
        try:
            with open(path, encoding="utf-8") as handle:
                value = float(json.load(handle)["start_ts"])
            return value
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
        now = time.time()
        os.makedirs(self.log_dir, exist_ok=True)
        persist.atomic_write(path, {
            "start_ts": now,
            "note": "ladder counts official settlements entered at or after this time",
        })
        return now

    def _rows(self, mode: str | None) -> tuple[list[dict], int]:
        rows = []
        unknown = 0
        try:
            with open(self.csv_path, newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    if not settlement.row_is_official(row):
                        continue
                    ts = _parse_ts(row.get("entry_time_la"))
                    if ts is None or ts < self.start_ts:
                        continue
                    try:
                        float(row["pnl_usd"])
                        float(row["cost_usd"])
                    except (TypeError, ValueError, KeyError):
                        continue
                    if settlement.normalize_mode(row.get("mode")) not in ("paper", "live"):
                        unknown += 1
                        continue
                    if not _row_counts_for_mode(row, mode):
                        continue
                    kept = dict(row)
                    kept["_ts"] = ts
                    rows.append(kept)
        except FileNotFoundError:
            return [], 0
        rows.sort(key=lambda item: item["_ts"])
        return rows, unknown

    def refresh(self, mode: str | None = None) -> dict:
        try:
            mtime = os.path.getmtime(self.csv_path)
        except OSError:
            mtime = None
        if not self._loaded or mtime != self._mtime or mode != self._mode:
            self._mtime = mtime
            self._mode = mode
            self._loaded = True
            rows, unknown = self._rows(mode)
            decision = decide(rows, self.cfg)
            want = _account_mode(mode) or ""
            decision["mode"] = want
            decision["unknown_excluded"] = unknown
            if unknown:
                decision["reasons"] = list(decision["reasons"]) + [
                    f"excluded {unknown} settlement(s) with mode unknown from the {want or 'paper and live'} bankroll"
                ]
                log.info(
                    "excluded %s settlement(s) with mode unknown from the %s ladder bankroll",
                    unknown,
                    want or "paper and live",
                )
            self.current = decision
        return self.current

    def stake(self, mode: str | None = None) -> float:
        return self.refresh(mode)["stake_usd"]

    def open_cost_limit(self, configured: float) -> float:
        """Return the configured open-cost cap. A larger rung cannot raise it."""
        return float(configured or 0)
