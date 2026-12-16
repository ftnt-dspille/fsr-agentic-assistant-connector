"""soak: a week of normal volume compressed into ~24h, and the check that every
planted token produced a case.

No box, no model. Each test pins one rule the soak depends on: the volume and
the source mix come from the measured weekly count, every event has its own
token, an interrupted job never double-plants or loses an event, a token with no
case is a miss, and a source whose ingestion cannot reach the box is named, a hunt run with no summary
does not crash the report, a box read is retried under the shared patience policy, and each
triaged needle or noise case is scored against its planted role.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import box_patience as BP  # noqa: E402
import soak as S  # noqa: E402

START = 1_800_000_000.0


def _plan(**kw):
    return S.build_plan(week_triaged=kw.pop("week", 238), hours=kw.pop("hours", 24), start=START, **kw)


def test_volume_is_a_weeks_count_in_one_day():
    assert len(_plan()) == 238
    assert len(_plan(hours=12)) == 119           # the same rate over half the time
    assert S.plan_total(238, 24, days=7, scale=1) == 34   # 1x is a normal day


def test_mix_follows_shares_and_adds_up():
    ev = _plan()
    by = {s: sum(1 for e in ev if e["source"] == s) for s in S.SHARES}
    assert sum(by.values()) == 238
    assert by["siem"] > by["snow"] > by["edr"] > 0
    assert by["edr"] <= len(S.EDR_POOL)           # each EDR plant spends a never-seen destination


def test_noise_is_mixed_in_and_edr_has_none():
    ev = _plan()
    noise = [e for e in ev if e["role"] == "noise"]
    assert 0.2 < len(noise) / len(ev) < 0.5
    assert not [e for e in noise if e["source"] == "edr"]
    assert {e["label"] for e in ev if e["source"] == "siem" and e["role"] == "needle"} == {"needle"}


def test_events_are_spread_over_the_window_in_order():
    ev = _plan()
    dues = [e["due"] for e in ev]
    assert dues == sorted(dues)
    assert START <= dues[0] < START + 3600 and dues[-1] > START + 23 * 3600
    assert len({e["id"] for e in ev}) == len(ev)


def test_due_events_skip_future_done_and_exhausted():
    ev = [{"id": "a", "due": 1, "status": "planted", "attempts": 1},
          {"id": "b", "due": 2, "status": "pending", "attempts": 0},
          {"id": "c", "due": 3, "status": "failed", "attempts": 1},
          {"id": "d", "due": 4, "status": "failed", "attempts": S.MAX_ATTEMPTS},
          {"id": "e", "due": 99, "status": "pending", "attempts": 0}]
    assert [e["id"] for e in S.due_events(ev, now=10)] == ["b", "c"]
    assert [e["id"] for e in S.due_events(ev, now=10, limit=1)] == ["b"]


def test_tick_records_failure_and_never_double_plants(tmp_path):
    state = {"events": [{"id": "a", "due": 1, "status": "pending", "attempts": 0, "source": "siem"},
                        {"id": "b", "due": 1, "status": "pending", "attempts": 0, "source": "edr"}]}
    path = tmp_path / "s.json"
    calls = []

    def plant(ev):
        calls.append(ev["id"])
        if ev["id"] == "b":
            raise RuntimeError("generator exited 1")
        ev["token"] = "NDL-1"

    r = S.tick(state, path, now=10, plant=plant)
    assert (r["planted"], r["failed"]) == (1, 1)
    assert state["events"][1]["status"] == "failed" and "generator exited 1" in state["events"][1]["error"]
    S.tick(S.load(path), path, now=20, plant=plant)          # a later tick: only the failed one retries
    assert calls == ["a", "b", "b"]


def test_lock_refuses_a_second_tick(tmp_path):
    with S.locked(tmp_path / "s.json") as first:
        with S.locked(tmp_path / "s.json") as second:
            assert first is True and second is False


def test_a_token_with_no_case_is_a_miss():
    ev = [{"id": "a", "source": "siem", "status": "planted", "token": "NDL-aaa"},
          {"id": "b", "source": "snow", "status": "planted", "token": "NDL-bbb"},
          {"id": "c", "source": "siem", "status": "pending", "token": ""}]
    alerts = {"NDL-aaa": [{"uuid": "u1"}]}
    located = {e["id"]: S.locate(e, lambda t: alerts.get(t, []), "", {"auto:alerts:u1"})
               for e in ev if e["status"] == "planted"}
    assert located["a"] == {"case": "u1", "via": "alert", "triaged": True}
    assert [m["id"] for m in S.misses(ev, located)] == ["b"]     # unplanted events are not misses


def test_edr_event_counts_when_a_hunt_names_its_destination():
    e = {"id": "a", "source": "edr", "status": "planted", "token": "1.1.1.2"}
    nothing = lambda t: []  # noqa: E731
    assert S.locate(e, nothing, "connect to 11.1.1.25 blocked", set())["case"] is None   # not a substring match
    assert S.locate(e, nothing, "connect to 1.1.1.2 blocked", set())["via"] == "hunt"


def test_ingestion_gap_names_dead_and_missing_paths():
    sched = [{"name": "Ingestion_fortinet-fortisiemv2_x", "enabled": True, "kwargs": {"wf_iri": "/wf/live"}},
             {"name": "FortiEDR Ingestion - Fetch Events", "enabled": True, "kwargs": {"wf_iri": "/wf/dead"}}]
    gaps = S.ingestion_gaps(sched, lambda iri: iri == "/wf/live")
    assert {g["source"] for g in gaps} == {"edr", "snow"}
    assert "inactive" in next(g for g in gaps if g["source"] == "edr")["why"]
    assert "no enabled" in next(g for g in gaps if g["source"] == "snow")["why"]
    assert S.ingestion_gaps(sched[:1], lambda iri: True, sources=("siem",)) == []


def test_failed_triage_picks_errored_auto_and_hunt_turns_only():
    audit = {"sessions": [{"session_id": "auto:alerts:1"}, {"session_id": "chat-1"}, {"session_id": "hunt:x:2"}],
             "turns": [{"session_id": "auto:alerts:1", "error": "model timeout", "at": "t"},
                       {"session_id": "chat-1", "error": "boom"},
                       {"session_id": "hunt:x:2", "error": None}]}
    assert [f["session"] for f in S.failed_triage(audit, 0)] == ["auto:alerts:1"]


def test_window_counts_one_row_per_hour_and_refused_window_raises():
    def op(name, p):
        return {"ok": True, "handled": {"triaged": 2, "handled": 1, "sent_to_you": 1}, "hunts": {"runs": 1}}
    rows = S.window_counts(op, START, START + 3 * 3600)
    assert len(rows) == 3 and rows[0]["triaged"] == 2
    with pytest.raises(RuntimeError):
        S.window_counts(lambda n, p: {"ok": False}, START, START + 3600)


def test_trimmed_scenario_plants_one_record():
    sc = {"name": "x", "items": [{"label": "a"}, {"label": "b"}]}
    assert S.trimmed(sc, "b")["items"] == [{"label": "b"}]
    with pytest.raises(KeyError):
        S.trimmed(sc, "zz")


class _Alerts:
    """A stand-in client whose alert query returns fixed rows."""
    def __init__(self, rows):
        self.rows = rows

    def post(self, path, body):
        return {"hydra:member": self.rows}


def test_alert_match_is_the_whole_token_not_a_substring():
    rows = [{"name": "CVE-2026-1: OpenAlgo 1.0.0.29 before 2.0", "description": ""},
            {"name": "1533489 - ubuntu", "description": "dest 8.8.8.8, 1.0.0.2, 9.9.9.9"}]
    got = S.find_alerts(_Alerts(rows), "1.0.0.2")
    assert [a["name"] for a in got] == ["1533489 - ubuntu"]


def _siem(**kw):
    return {"id": "a", "source": "siem", "status": "planted", "planted_at": 1000.0, "token": "NDL-1",
            "scenario": "siem_incident_needle", "label": "needle", **kw}


def test_siem_plants_are_raised_to_high_once_readable(tmp_path):
    ev = _siem()
    state = {"events": [ev]}
    seen = []
    assert S.settle(state, tmp_path / "s.json", 1000 + 10, lambda e: seen.append(e) or True)["raised"] == 0   # too fresh
    ready = iter([False, True])
    r1 = S.settle(state, tmp_path / "s.json", 1000 + 60, lambda e: next(ready))
    assert (r1["waiting"], r1["raised"]) == (1, 0) and not ev.get("severity_set")
    r2 = S.settle(state, tmp_path / "s.json", 1000 + 120, lambda e: next(ready))
    assert r2["raised"] == 1 and ev["severity_set"] == S.SIEM_SEVERITY == "HIGH"
    assert S.settle(state, tmp_path / "s.json", 1000 + 180, lambda e: pytest.fail("raised twice"))["raised"] == 0


def test_settle_skips_other_sources_and_gives_up_late():
    evs = [{**_siem(), "source": "edr"}, _siem(planted_at=1000.0 - S.SETTLE_GIVE_UP_S - 1)]
    assert S.settle_due(evs, 1000.0 + 100) == []


def test_raise_siem_severity_sets_each_found_incident_high():
    calls = []

    class Res:
        ok = True

    class C:
        class connectors:
            @staticmethod
            def execute(conn, op, config=None, params=None):
                calls.append((op, params))
                return Res()

    import planter_sources as PS
    orig = PS.find
    PS.find = lambda c, sc, ent: ["77"] if ent["token"] == "NDL-1" else []
    try:
        sc = {"name": "n", "connector": "fortinet-fortisiemv2", "items": [{"label": "needle", "host": "h"}]}
        assert S.raise_siem_severity(_siem(), load_scenario=lambda n: sc, client=C, config="cfg")
        assert calls == [("update_incident_severity", {"incident_id": "77", "severity": "HIGH"})]
        assert not S.raise_siem_severity(_siem(token="NDL-2"), load_scenario=lambda n: sc, client=C, config="cfg")
    finally:
        PS.find = orig


# ------------------------------------------- report: null summary, patience, verdicts --
def _report_world(tmp_path, monkeypatch, hunts):
    """A saved soak state and a fake box for cmd_report; the hunt list is what each test varies."""
    state = {"started": time.time() - 3600, "hours": 1, "week_triaged": 0, "days_measured": 7,
             "plant_env": "p", "watch_env": "w", "events": [], "configs": {}}
    path = tmp_path / "soak.json"
    S.save(state, path)
    ops = {"list_hunts": {"hunts": hunts},
           "export_audit": {"json": "{}", "counts": {}},
           "shift_summary": {"ok": True, "handled": {"triaged": 2, "handled": 1, "sent_to_you": 1},
                             "hunts": {"runs": 1}}}
    monkeypatch.setattr(S, "_client", lambda env: object())
    monkeypatch.setattr(S, "_op", lambda c, config=None: lambda name, params: ops[name])
    # Every source has a live ingestion path, so the only thing that can fail the report is the test subject.
    schedules = [{"name": f"Ingestion_{k}", "enabled": True, "kwargs": {"wf_iri": "/wf/live"}}
                 for k in ("fortisiem", "fortiedr", "servicenow")]
    monkeypatch.setattr(S, "_schedules", lambda c: schedules)
    monkeypatch.setattr(S, "_wf_active_fn", lambda c: (lambda iri: True))
    return path


def test_report_survives_a_hunt_run_with_no_summary(tmp_path, monkeypatch, capsys):
    # A hunt run with a null summary used to crash the report (join over None).
    path = _report_world(tmp_path, monkeypatch, hunts=[{"runs": [{"summary": None}, {"summary": "found 2"}]}])
    assert S.cmd_report(SimpleNamespace(state=str(path), json=True)) == 0
    assert json.loads(capsys.readouterr().out)["verdicts"] == {}


def test_export_audit_runs_under_its_own_timeout_and_the_client_gets_its_timeout_back():
    seen = []

    class Client:
        timeout = 90

        class connectors:
            @staticmethod
            def execute(conn, name, config=None, params=None):
                seen.append((name, Client.timeout))
                return SimpleNamespace(data={})

    op = S._op(Client)
    op("export_audit", {})
    op("shift_summary", {})
    assert seen == [("export_audit", BP.timeout_for("export_audit")), ("shift_summary", BP.timeout_for("shift_summary"))]
    assert seen[0][1] == 180 and seen[1][1] == 90
    assert Client.timeout == 90


def test_a_gateway_error_on_a_box_read_is_retried_and_reported_slow():
    calls, slept, slow = [], [], []

    class GatewayError(Exception):
        status_code = 503

    def op(name, params):
        calls.append(name)
        if len(calls) == 1:
            raise GatewayError("bad gateway")
        return {"ok": True}

    assert S._patient(op, slow, sleep=slept.append)("shift_summary", {}) == {"ok": True}
    assert len(calls) == 2 and slept == [BP.BACKOFF_START_S]
    assert "slow but healthy" in slow[0]


def test_a_non_transient_box_error_is_not_retried():
    def op(name, params):
        raise ValueError("bad params")

    with pytest.raises(ValueError):
        S._patient(op, [], sleep=lambda s: pytest.fail("retried a non-transient error"))("list_hunts", {})


def _triaged(i, role, src="siem", via="alert", triaged=True):
    ev = {"id": f"e{i}", "source": src, "role": role, "status": "planted"}
    return ev, {"case": f"u{i}", "via": via, "triaged": triaged}


def test_verdicts_score_needle_and_noise_against_their_planted_role():
    pairs = [_triaged(1, "needle"), _triaged(2, "needle"), _triaged(3, "noise"), _triaged(4, "noise"),
             _triaged(5, "needle"), _triaged(6, "noise"), _triaged(7, "noise"), _triaged(8, "needle")]
    disp = {"u1": "true_positive", "u2": "suspicious", "u3": "benign", "u4": "false_positive",
            "u5": "benign", "u6": None, "u7": "true_positive", "u8": "needs_more_info"}
    events = [e for e, _ in pairs]
    located = {e["id"]: loc for e, loc in pairs}
    got = S.score_verdicts(events, located, lambda uid: disp[uid])["siem"]
    assert (got["scored"], got["correct"], got["wrong"], got["no_verdict"]) == (8, 4, 3, 1)
    assert got["accuracy"] == 0.5
    assert {w["id"] for w in got["wrong_cases"]} == {"e5", "e7", "e8"}


def test_only_triaged_alert_cases_are_scored():
    edr = {"id": "x", "source": "edr", "role": "needle", "status": "planted"}
    untriaged = {"id": "y", "source": "siem", "role": "noise", "status": "planted"}
    missed = {"id": "z", "source": "snow", "role": "needle", "status": "planted"}
    located = {"x": {"case": "hunt", "via": "hunt", "triaged": True},
               "y": {"case": "u9", "via": "alert", "triaged": False},
               "z": {"case": None, "via": None, "triaged": False}}
    asked = []
    got = S.score_verdicts([edr, untriaged, missed], located, lambda uid: asked.append(uid))
    assert got["edr"]["scored"] == 0 and got["edr"]["not_scored"] == 1
    assert got["siem"]["scored"] == 0 and got["siem"]["not_scored"] == 1
    assert got["snow"]["scored"] == 0 and got["snow"]["not_scored"] == 1
    assert asked == []


def test_verdict_of_reads_the_last_verdict_card_of_the_auto_session():
    seen = []

    def op(name, params):
        seen.append((name, params))
        return {"turns": [{"transcript": [{"type": "text", "text": "looking"},
                                          {"type": "verdict_card", "disposition": "benign"}]},
                          {"transcript": [{"type": "verdict_card", "disposition": "true_positive"}]}]}

    assert S.verdict_of(op, "u9") == "true_positive"
    assert seen == [("chat_history", {"session_id": "auto:alerts:u9"})]


def test_verdict_of_is_none_when_no_verdict_card_was_stored():
    assert S.verdict_of(lambda n, p: {"turns": [{"transcript": [{"type": "text", "text": "x"}]}]}, "u9") is None
    assert S.verdict_of(lambda n, p: {"turns": []}, "u9") is None
