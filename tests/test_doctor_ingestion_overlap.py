"""doctor: an ingestion schedule whose runs (child runs included) outlast its interval, or that runs
more than three runs of one playbook at once, is named with the interval to lengthen it to."""
from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import doctor  # noqa: E402

NOW = time.time()
WF = "/api/3/workflows/fg-ingest"
CHILD_WF = "/api/3/workflows/fetch-and-create"


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _run(pk: int, start: float, minutes: float, status: str = "finished", template: str = WF, parent=None) -> dict:
    run = {"@id": f"/api/wf/api/workflows/{pk}/", "pk": pk, "template_iri": template, "status": status,
           "created": _iso(start), "modified": _iso(start + minutes * 60)}
    if parent is not None:
        run["parent_wf"] = f"/api/wf/api/workflows/{parent}/"
    return run


class _Client:
    """Answers the three reads _ingestion_overlap makes: scheduler rows, runs of one template, child runs."""

    def __init__(self, rows, runs, children):
        self.rows, self.runs, self.children = rows, runs, children

    def get(self, path, params=None):
        params = params or {}
        if path.startswith("/api/wf/api/scheduled/"):
            return {"hydra:member": self.rows}
        if params.get("parent_wf__isnull") == "False":
            return {"hydra:member": self.children}
        return {"hydra:member": [r for r in self.runs if r["template_iri"] == params.get("template_iri")]}


def _schedule(cron: dict, name: str = "Ingestion_fortinet-fortiguard-threat-intel") -> dict:
    return {"name": name, "enabled": True, "crontab": cron, "kwargs": {"wf_iri": WF}}


HOURLY = {"minute": "0", "hour": "*", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"}
EVERY_6H = {"minute": "0", "hour": "*/6", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"}


def test_cron_gap_is_read_from_the_crontab():
    assert doctor._cron_interval_s(HOURLY) == 3600
    assert doctor._cron_interval_s(EVERY_6H) == 6 * 3600
    assert doctor._cron_interval_s({"minute": "30", "hour": "2", "day_of_month": "*", "month_of_year": "*",
                                    "day_of_week": "1"}) == 7 * 86400
    assert doctor._cron_interval_s({"minute": "0", "hour": "0", "day_of_month": "1", "month_of_year": "*",
                                    "day_of_week": "*"}) is None


def test_nine_concurrent_child_runs_of_an_hourly_schedule_warn_and_name_it():
    children = [_run(100 + i, NOW - 600 + i, 10, template=CHILD_WF, parent=1) for i in range(9)]
    c = _Client([_schedule(HOURLY)], [_run(1, NOW - 600, 10)], children)
    got = doctor._ingestion_overlap(c)
    assert got.status == "WARN", got
    assert "Ingestion_fortinet-fortiguard-threat-intel" in got.detail
    assert "9 runs of one playbook at once" in got.detail
    assert "lengthen it to every" in got.detail


def test_a_run_longer_than_its_interval_warns_with_a_longer_interval():
    c = _Client([_schedule(HOURLY, "Ingestion_slow_feed")], [_run(2, NOW - 4000, 75)], [])
    got = doctor._ingestion_overlap(c)
    assert got.status == "WARN" and "Ingestion_slow_feed" in got.detail
    assert "75 min against a 1 h interval" in got.detail and "every 3 h" in got.detail


def test_six_hourly_schedule_with_short_quiet_runs_passes():
    quiet = [_run(300 + i, NOW - 300 + i, 10, template=CHILD_WF, parent=4) for i in range(2)]
    c = _Client([_schedule(EVERY_6H)], [_run(4, NOW - 300, 10)], quiet)
    got = doctor._ingestion_overlap(c)
    assert got.status == "PASS", got


def test_disabled_and_runner_schedules_are_not_compared():
    rows = [dict(_schedule(HOURLY), enabled=False),
            _schedule(HOURLY, "agent-hunt:fortiedr sweep")]
    children = [_run(400 + i, NOW - 60, 30, template=CHILD_WF, parent=5) for i in range(9)]
    c = _Client(rows, [_run(5, NOW - 60, 30)], children)
    assert doctor._ingestion_overlap(c).status == "PASS"
