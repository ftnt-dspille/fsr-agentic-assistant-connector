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


class _Res:
    def __init__(self, ok, message=""):
        self.ok, self.message = ok, message


def test_a_source_that_is_down_fails_a_real_read_even_with_a_config():
    down = lambda n, op, cfg, p: _Res(False, "502 on POST /pub/incident: VM FSM_Supervisor is not running")  # noqa: E731
    got = doctor._source_read_check("fortinet-fortisiemv2", "6.1.6", "cfg", down)
    assert got.status == "FAIL" and "FSM_Supervisor is not running" in got.detail
    boom = lambda n, op, cfg, p: (_ for _ in ()).throw(RuntimeError("connection refused"))  # noqa: E731
    assert doctor._source_read_check("servicenow", "3.6.0", None, boom).status == "FAIL"
    up = lambda n, op, cfg, p: _Res(True)  # noqa: E731
    assert doctor._source_read_check("fortinet-fortiedr", "2.1.0", None, up).status == "PASS"


def test_every_source_read_names_a_known_operation_and_is_run_through_the_default_config():
    from types import SimpleNamespace as NS
    calls = []

    class C:
        class connectors:
            @staticmethod
            def list_configured(refresh=True):
                return [NS(name="servicenow", version="3.6.0", configurations=[{"name": "a", "default": False},
                                                                               {"name": "mock", "default": True}])]

            @staticmethod
            def execute(name, op, config=None, params=None):
                calls.append((name, op, config))
                return _Res(False, "down")
    got = doctor._source_reads(C)
    assert calls == [("servicenow", "advance_search", "mock")] and got[0].status == "FAIL"
