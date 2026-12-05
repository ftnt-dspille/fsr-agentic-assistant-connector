"""doctor: an enabled ingestion schedule whose playbook is inactive or missing is named."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import doctor  # noqa: E402


def _row(name, iri, enabled=True):
    return {"name": name, "enabled": enabled, "kwargs": {"wf_iri": iri}}


def test_inactive_and_missing_ingestion_playbooks_are_named():
    rows = [_row("FortiEDR Ingestion - Fetch Events (lab)", "/api/3/workflows/a"),
            _row("Ingestion_fortinet-fortisiemv2_x", "/api/3/workflows/b"),
            _row("Ingest ServiceNow tickets", "/api/3/workflows/c"),
            _row("Ingestion_thing", "")]
    state = {"/api/3/workflows/a": "inactive", "/api/3/workflows/b": "active",
             "/api/3/workflows/c": "missing"}.get
    dead = doctor._dead_ingestion(rows, state)
    assert dead == ["FortiEDR Ingestion - Fetch Events (lab) (inactive)",
                    "Ingest ServiceNow tickets (missing)", "Ingestion_thing (missing)"]


def test_disabled_unrelated_and_hunt_schedules_are_ignored_and_doubled_iri_is_cut():
    rows = [_row("Ingestion_off", "/api/3/workflows/x", enabled=False),
            _row("Purge Stats Data", "/api/3/workflows/y"),
            _row("agent-hunt:fortiedr sweep", "/api/3/workflows/z"),
            _row("Ingestion_fortiguard", "/api/3/workflows//api/3/workflows/real")]
    seen = []
    dead = doctor._dead_ingestion(rows, lambda iri: seen.append(iri) or "active")
    assert dead == [] and seen == ["/api/3/workflows/real"]
