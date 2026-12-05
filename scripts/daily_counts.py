#!/usr/bin/env python3
"""Per-day counts of what the assistant did unattended, read from stored data.

For a week-long unattended run (roadmap S2): cases handled, cases escalated to
an analyst, and errors, one row per UTC day. Every number comes from the
connector's own `shift_summary` op (a deterministic digest over the stored
sessions and hunt runs, no model), asked once per day window, so a count here
equals what the Monitor and the shift email show for the same window.

    daily_counts.py --env <box .env> --days 7 [--since <ISO date|epoch>] [--json]

Columns: triaged (cases the assistant took, auto-triage plus hunt cases),
handled (finished without needing a person), escalated (sent to an analyst),
closed (closed by an enforced rule), reopened (a person reopened a close),
deferred (held back by the storm cap), hunts (scheduled hunt runs), findings,
errors (hunt runs that failed).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

DAY = 86400
COLUMNS = ("triaged", "handled", "escalated", "closed", "reopened",
           "deferred", "hunts", "findings", "errors")


def day_start(ts: float) -> float:
    """The epoch of 00:00 UTC on the day `ts` falls in."""
    return ts - (ts % DAY)


def parse_since(text: str) -> float:
    """An epoch, or an ISO date/datetime (read as UTC)."""
    try:
        return float(text)
    except ValueError:
        d = datetime.fromisoformat(text)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _row(day: float, digest: dict) -> dict:
    h, hu = digest.get("handled") or {}, digest.get("hunts") or {}
    return {
        "day": time.strftime("%Y-%m-%d", time.gmtime(day)),
        "triaged": int(h.get("triaged", 0)),
        "handled": int(h.get("handled", 0)),
        "escalated": int(h.get("sent_to_you", 0)),
        "closed": int(h.get("closed", 0)),
        "reopened": int(h.get("reopened", 0)),
        "deferred": int(h.get("deferred", 0)),
        "hunts": int(hu.get("runs", 0)),
        "findings": int(hu.get("findings", 0)),
        "errors": int(hu.get("failed", 0)),
    }


def daily_counts(op: Callable[[str, dict], dict], since: float,
                 now: Optional[float] = None, days: Optional[int] = None) -> list[dict]:
    """One row per UTC day from the day containing `since` through `now` (or
    `days` days when given). The current day is cut at `now`. Raises
    RuntimeError when the box refuses a window, so a gap never reads as zero."""
    now = time.time() if now is None else now
    first = day_start(since)
    last = day_start(now) + DAY if days is None else first + days * DAY
    rows, t = [], first
    while t < last and t < now:
        until = min(t + DAY, now)
        res = op("shift_summary", {"hours": (until - t) / 3600.0, "until": until})
        if not isinstance(res, dict) or not res.get("ok"):
            raise RuntimeError(f"shift_summary failed for {time.strftime('%Y-%m-%d', time.gmtime(t))}: "
                               f"{(res or {}).get('error') if isinstance(res, dict) else res}")
        rows.append(_row(t, res))
        t += DAY
    return rows


def totals(rows: list[dict]) -> dict:
    return {"day": "total", **{c: sum(r[c] for r in rows) for c in COLUMNS}}


def render(rows: list[dict]) -> str:
    cols = ("day",) + COLUMNS
    body = rows + ([totals(rows)] if rows else [])
    widths = {c: max(len(c), *(len(str(r[c])) for r in body)) if body else len(c) for c in cols}
    line = lambda r: "  ".join(str(r[c]).rjust(widths[c]) if c != "day" else str(r[c]).ljust(widths[c])  # noqa: E731
                               for c in cols)
    head = line({c: c for c in cols})
    return "\n".join([head, "-" * len(head), *(line(r) for r in body)])


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env", required=True, help="box .env")
    ap.add_argument("--since", help="window start: ISO date or epoch (default: --days ago)")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    from session_analyze import box_op
    now = time.time()
    since = parse_since(a.since) if a.since else now - (a.days - 1) * DAY
    try:
        rows = daily_counts(box_op(a.env), since, now,
                            days=None if not a.since else a.days)
    except RuntimeError as ex:
        print(f"daily-counts: {ex}", file=sys.stderr)
        return 1
    except Exception as ex:  # noqa: BLE001 -- unreachable box: say so, do not trace
        print(f"daily-counts: box unreachable ({type(ex).__name__})", file=sys.stderr)
        return 1
    print(json.dumps({"days": rows, "total": totals(rows)}, indent=1) if a.json else render(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
