#!/usr/bin/env python3
"""Count entry-skip reasons in logs/events/skips.jsonl.

Paper and live write the same file. Each line is one skip decision for a
window, side, and reason set. Repeated evaluations of that same skip are not
written again. This script does not place orders and does not enable live mode.

  python skip_report.py
  python skip_report.py --day YYYY-MM-DD
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RELATIVE_LOG = os.path.join("events", "skips.jsonl")
DEFAULT_PATH = os.path.join(HERE, "logs", RELATIVE_LOG)
# Always shown, even at zero, so the price-band codes stay visible.
ALWAYS = ("price_floor", "price_cap")


def record(slug, side, plan, min_price, max_price) -> dict:
    """One skips.jsonl object. `reason` prefers the price-band code."""
    reasons = [str(item) for item in (plan.get("reasons") or [])]
    if "price_floor" in reasons:
        primary = "price_floor"
    elif "price_cap" in reasons:
        primary = "price_cap"
    else:
        primary = reasons[0] if reasons else None
    edge = plan.get("edge")
    return {
        "type": "skip",
        "reason": primary,
        "reasons": reasons,
        "slug": slug,
        "side": side,
        "ask": plan.get("best_ask"),
        "edge": None if edge is None else round(float(edge), 4),
        "min_price": min_price,
        "max_price": max_price,
    }


def reasons_of(row: dict) -> list[str]:
    reasons = row.get("reasons")
    if isinstance(reasons, list) and reasons:
        return [str(item) for item in reasons]
    reason = row.get("reason")
    if reason:
        return [str(reason)]
    return []


def load_rows(path: str):
    if not path or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def count_reasons(rows, day: str | None = None) -> tuple[dict[str, int], int]:
    counts: dict[str, int] = {}
    matched = 0
    for row in rows:
        if day is not None and not str(row.get("ts_la") or "").startswith(day):
            continue
        matched += 1
        for reason in reasons_of(row):
            counts[reason] = counts.get(reason, 0) + 1
    return counts, matched


def format_report(counts: dict[str, int], n_lines: int, path: str, day: str | None) -> str:
    shown = dict(counts)
    for code in ALWAYS:
        shown.setdefault(code, 0)
    ordered = list(ALWAYS) + sorted(
        (key for key in shown if key not in ALWAYS),
        key=lambda key: (-shown[key], key),
    )
    lines = [f"skip reasons: {path}"]
    if day:
        lines.append(f"day: {day}")
    for key in ordered:
        lines.append(f"  {key}: {shown[key]}")
    lines.append(f"lines: {n_lines}")
    lines.append("orders: not sent")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Count skip reasons. Does not trade.")
    parser.add_argument("--day", default=None, help="America/Los_Angeles day YYYY-MM-DD. Default: every row in the file.")
    parser.add_argument("--path", default=DEFAULT_PATH, help="Skip log. Default: logs/events/skips.jsonl next to this script.")
    args = parser.parse_args(argv)
    counts, n_lines = count_reasons(load_rows(args.path), args.day)
    print(format_report(counts, n_lines, args.path, args.day))
    return 0


if __name__ == "__main__":
    sys.exit(main())
