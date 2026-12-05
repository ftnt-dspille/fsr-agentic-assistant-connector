"""daily_counts: per-day unattended counts from the shift_summary op.

A fake op answers shift_summary from per-window data, so no box and no model.
Each test pins one behaviour: day windows are UTC-aligned, the partial current
day is cut at now, the columns map from the digest, a refused window raises
rather than reading as zero.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import daily_counts as dc  # noqa: E402

DAY = 86400
D0 = 1_800_000_000 - (1_800_000_000 % DAY)  # a UTC midnight


def _digest(triaged=0, handled=0, sent=0, closed=0, reopened=0, deferred=0,
            runs=0, findings=0, failed=0):
    return {"ok": True,
            "handled": {"triaged": triaged, "handled": handled, "sent_to_you": sent,
                        "closed": closed, "reopened": reopened, "deferred": deferred},
            "hunts": {"runs": runs, "findings": findings, "failed": failed}}


def _op(by_day, calls=None):
    def op(name, params):
        assert name == "shift_summary"
        if calls is not None:
            calls.append(params)
        start = params["until"] - params["hours"] * 3600
        return by_day[int(round(start))]
    return op


def test_one_row_per_utc_day_with_mapped_columns():
    by_day = {D0: _digest(triaged=5, handled=2, sent=3, closed=1, runs=4, findings=1, failed=1),
              D0 + DAY: _digest(triaged=1, sent=1, deferred=2, reopened=1)}
    rows = dc.daily_counts(_op(by_day), D0 + 3600, now=D0 + 2 * DAY)
    assert [r["day"] for r in rows] == [dc.time.strftime("%Y-%m-%d", dc.time.gmtime(D0)),
                                       dc.time.strftime("%Y-%m-%d", dc.time.gmtime(D0 + DAY))]
    assert rows[0] == {"day": rows[0]["day"], "triaged": 5, "handled": 2, "escalated": 3,
                       "closed": 1, "reopened": 0, "deferred": 0, "hunts": 4,
                       "findings": 1, "errors": 1}
    assert (rows[1]["escalated"], rows[1]["deferred"], rows[1]["reopened"]) == (1, 2, 1)


def test_windows_are_midnight_aligned_and_today_is_cut_at_now():
    calls: list = []
    now = D0 + DAY + 6 * 3600
    by_day = {D0: _digest(), D0 + DAY: _digest()}
    dc.daily_counts(_op(by_day, calls), D0 + 17 * 3600, now=now)
    assert [round(c["hours"], 3) for c in calls] == [24.0, 6.0]
    assert calls[0]["until"] == D0 + DAY and calls[1]["until"] == now


def test_days_limits_the_span_from_since():
    by_day = {D0 + i * DAY: _digest(triaged=i) for i in range(5)}
    rows = dc.daily_counts(_op(by_day), D0, now=D0 + 9 * DAY, days=3)
    assert [r["triaged"] for r in rows] == [0, 1, 2]


def test_a_refused_window_raises_instead_of_reading_as_zero():
    def op(name, params):
        return {"ok": False, "error": {"code": "bad_window"}}
    with pytest.raises(RuntimeError, match="shift_summary failed"):
        dc.daily_counts(op, D0, now=D0 + DAY)


def test_totals_and_render_include_every_column():
    rows = [dc._row(D0, _digest(triaged=2, sent=1, failed=1)),
            dc._row(D0 + DAY, _digest(triaged=3, sent=2))]
    t = dc.totals(rows)
    assert (t["triaged"], t["escalated"], t["errors"]) == (5, 3, 1)
    out = dc.render(rows)
    assert "total" in out and all(c in out.splitlines()[0] for c in dc.COLUMNS)


def test_parse_since_accepts_iso_date_and_epoch():
    assert dc.parse_since("2026-12-05") == dc.parse_since(str(dc.parse_since("2026-12-05")))
    assert dc.parse_since("2026-12-05T06:00:00") - dc.parse_since("2026-12-05") == 6 * 3600
