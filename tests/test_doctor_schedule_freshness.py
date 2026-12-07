"""doctor: an ingestion or hunt schedule whose last FINISHED run is older than its cron allows is named.

A schedule keeps firing while every run it makes fails, and the scheduler row looks alive (last_run_at moves).
The check reads the newest finished run against the schedule's own cron, so a stalled watermark or a hunt that
fails every hour is caught, with the newest failure's text as evidence.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import doctor  # noqa: E402

NOW = time.time()
WF = "/api/3/workflows/fortisiem-ingest"
HUNT_WF = "/api/3/workflows/hunt-runner"
HOURLY = {"minute": "0", "hour": "*", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"}
HUNT_CRON = {"minute": "0", "hour": "1,7,13,19", "day_of_month": "*", "month_of_year": "*", "day_of_week": "*"}


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _run(pk: int, end: float, status: str, template: str, result: str = "") -> dict:
    return {"@id": f"/api/wf/api/historical-workflows/{pk}/", "pk": pk, "template_iri": template,
            "status": status, "created": _iso(end - 600), "modified": _iso(end), "result": result}


def _schedule(name: str, cron: dict, wf: str, date_changed: float = NOW - 30 * 86400) -> dict:
    return {"name": name, "enabled": True, "crontab": cron, "kwargs": {"wf_iri": wf},
            "date_changed": _iso(date_changed)}


class _Client:
    """Answers the reads _schedule_freshness makes: scheduler rows and run history of one template."""

    def __init__(self, rows, runs):
        self.rows, self.runs = rows, runs

    def get(self, path, params=None):
        params = params or {}
        if path.startswith("/api/wf/api/scheduled/"):
            return {"hydra:member": self.rows}
        if path.startswith("/api/wf/api/historical-workflows/") or path.startswith("/api/wf/api/workflows/"):
            iri = params.get("template_iri")
            return {"hydra:member": [r for r in self.runs if r["template_iri"] == iri]}
        raise AssertionError(f"unexpected read {path}")


def test_hourly_ingestion_whose_runs_all_fail_since_noon_is_named_with_its_error():
    failing = [_run(i, NOW - i * 3600, "failed", WF, "POST /pub/incident failed after 3 attempts") for i in range(1, 4)]
    finished_old = [_run(50, NOW - 4 * 3600, "finished", WF)]
    c = _Client([_schedule("Ingestion_fortinet-fortisiemv2_ingest", HOURLY, WF)], finished_old + failing)
    got = doctor._schedule_freshness(c)
    assert got.status == "FAIL", got
    assert "Ingestion_fortinet-fortisiemv2_ingest" in got.detail
    assert "last finished run 4.0 h ago against a 1 h schedule" in got.detail
    assert "POST /pub/incident failed after 3 attempts" in got.detail


def test_hourly_ingestion_that_finished_recently_passes():
    c = _Client([_schedule("Ingestion_fortinet-fortisiemv2_ingest", HOURLY, WF)],
                [_run(60, NOW - 20 * 60, "finished", WF)])
    assert doctor._schedule_freshness(c).status == "PASS"


def test_four_a_day_hunt_with_no_finished_run_for_half_a_day_fails():
    c = _Client([_schedule("agent-hunt:EDR endpoint sweep", HUNT_CRON, HUNT_WF)],
                [_run(70, NOW - 13 * 3600, "finished", HUNT_WF),
                 _run(71, NOW - 1 * 3600, "failed", HUNT_WF, "502 Bad Gateway")])
    got = doctor._schedule_freshness(c)
    assert got.status == "FAIL" and "agent-hunt:EDR endpoint sweep" in got.detail, got


def test_four_a_day_hunt_within_its_gap_passes():
    c = _Client([_schedule("agent-hunt:EDR endpoint sweep", HUNT_CRON, HUNT_WF)],
                [_run(72, NOW - 5 * 3600, "finished", HUNT_WF)])
    assert doctor._schedule_freshness(c).status == "PASS"


def test_a_platform_housekeeping_job_is_not_compared():
    terminate = _schedule("Terminate awaiting for agent playbooks", HOURLY, "/api/3/workflows/x")
    c = _Client([terminate], [])
    assert doctor._schedule_freshness(c).status == "PASS"


def test_a_new_schedule_with_no_run_yet_is_not_failed():
    c = _Client([_schedule("Ingestion_new_feed", HOURLY, WF, date_changed=NOW - 60)], [])
    assert doctor._schedule_freshness(c).status == "PASS"


def test_a_read_error_is_skipped_not_passed():
    class Boom:
        def get(self, path, params=None):
            raise RuntimeError("502 Bad Gateway")
    got = doctor._schedule_freshness(Boom())
    assert got.status == "SKIP", got
