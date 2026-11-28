"""release_scores: the recorded row is derived from live_rows results, and
carries no box details (P3)."""
import json
import sys
from pathlib import Path

from scripts import release_scores as rs


def _row(passed, runs_ok):
    runs = [{"ok": ok, "tools": ["a", "b"], "secs": 10,
             "answer_checks": {"planted_token": {"ok": ok}, "planted_not_shown": {"ok": True}}}
            for ok in runs_ok]
    return {"row": "snow_planted_find_ticket", "passed": passed, "runs": runs}


def test_scenario_score_counts_found_and_distractors():
    s = rs.scenario_score(_row(1, [True, False]))
    assert s == {"passed": 1, "runs": 2, "found": 1, "cited": 1, "distractors_clean": 2,
                 "errors": 0, "tool_calls": 2.0, "secs": 10}


def test_record_roundtrip_and_no_box_details(tmp_path):
    rec = rs.build_record([_row(2, [True, True])], version="0.6.5", commit="abc1234",
                          model="anthropic/claude-haiku-5-5", role="experimental",
                          date="2026-11-13", runs=2, dirty=True)
    p = tmp_path / "s.jsonl"
    rs.append(rec, p)
    rs.append(rec, p)
    assert rs.load(p)[0]["commit"] == "abc1234+dirty"
    assert len(rs.load(p)) == 2
    text = p.read_text()
    assert "10." not in text and "http" not in text
    assert "find_ticket=2/2" in rs.table(rs.load(p))


def _host_row(oks, cited=True):
    """The affected_host row is graded by host_and_incident, not planted_token."""
    runs = [{"ok": ok, "tools": ["a"] * 4, "secs": 20,
             "answer_checks": {"host_and_incident": {"ok": ok},
                               "planted_not_shown": {"ok": True}}} for ok in oks]
    return {"row": "snow_planted_affected_host", "passed": sum(oks), "runs": runs}


def test_found_counts_the_rows_own_needle_check():
    """`found` used to read only planted_token, so the host_and_incident row
    scored found=0 even when every run named the host and the ticket."""
    s = rs.scenario_score(_host_row([True, True]))
    assert s["found"] == 2 and s["passed"] == 2


def test_cited_counts_runs_that_show_the_evidence():
    s = rs.scenario_score(_host_row([True, False]))
    assert s["cited"] == 1 and s["found"] == 1


def test_row_with_no_needle_check_scores_found_zero_not_a_crash():
    row = {"row": "x", "passed": 0, "runs": [{"ok": False, "tools": [], "secs": 1,
                                              "answer_checks": {}}]}
    assert rs.scenario_score(row)["found"] == 0


def test_record_carries_noise_and_sources_and_old_rows_still_load(tmp_path):
    rec = rs.build_record([_row(1, [True])], version="0.6.31", commit="abc1234", model="m",
                          role="experimental", date="2026-01-01", runs=1, dirty=False,
                          noise={"siem": 120, "edr": 40, "tickets": 3},
                          sources=["servicenow", "fortisiem", "fortiedr"])
    assert rec["noise"] == {"edr": 40, "siem": 120, "tickets": 3}
    assert rec["sources"] == ["servicenow", "fortisiem", "fortiedr"]
    old = {"version": "0.6.5", "commit": "x", "date": "d", "model": "m",
           "scenarios": {"snow_planted_find_ticket": {"passed": 1, "runs": 1}}}
    p = tmp_path / "s.jsonl"
    p.write_text(json.dumps(old) + "\n")
    rs.append(rec, p)
    out = rs.table(rs.load(p))
    assert "0.6.5" in out and "0.6.31" in out and "noise" in out


# ---- the agent must read the source the needles were planted in --------------------
from types import SimpleNamespace  # noqa: E402


class _Cfgs:
    """connectors.configurations / set_default_configuration, with a recorded log."""

    def __init__(self, default="dead-demo", names=("dead-demo", "mock-snow")):
        self.default, self.names, self.log = default, names, []
        self.connectors = self

    def configurations(self, connector):
        return [SimpleNamespace(name=n, default=(n == self.default)) for n in self.names]

    def set_default_configuration(self, connector, name=None, **_):
        self.log.append(("default", connector, name))
        self.default = name


def test_default_config_is_switched_for_the_run_and_restored():
    c = _Cfgs()
    with rs.default_config(c, "servicenow", "mock-snow"):
        assert c.default == "mock-snow"
    assert c.default == "dead-demo"


def test_default_config_is_restored_when_the_run_raises():
    c = _Cfgs()
    try:
        with rs.default_config(c, "servicenow", "mock-snow"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert c.default == "dead-demo"


def test_default_config_does_nothing_when_already_default_or_unnamed():
    c = _Cfgs(default="mock-snow")
    with rs.default_config(c, "servicenow", "mock-snow"):
        pass
    with rs.default_config(c, "servicenow", None):
        pass
    assert c.log == []


def test_the_gate_runs_the_rows_with_the_planted_config_as_default(tmp_path, monkeypatch):
    """The stored sessions of a 0/3 run showed the agent's run_op on the box's
    stale default ServiceNow config (401), never on the config the needles were
    planted in. The gate must flip the default around the rows and restore it."""
    c = _Cfgs()
    order = []

    def fake_py(*a):
        order.append((a[0].split("/")[-1], a[1], c.default))
        if a[0].endswith("live_rows.py"):
            Path(a[a.index("--out") + 1]).write_text(json.dumps([_row(1, [True])]))
        if a[1] == "plant":
            Path(a[a.index("--state") + 1]).write_text(json.dumps(
                {"items": [{"source": "servicenow", "label": "needle", "scenario": "snow_incident_needle",
                            "token": "t", "cleaned": False}]}))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(rs, "_py", fake_py)
    monkeypatch.setattr(rs, "_client", lambda: c)
    monkeypatch.setattr(rs, "_box_facts", lambda: ("0.0.1", "m"))
    monkeypatch.setattr(rs, "_noise", lambda *a: {})
    monkeypatch.setattr(rs, "SCORES", tmp_path / "s.jsonl")
    monkeypatch.setattr(sys, "argv", ["release_scores", "--config", "mock-snow", "--scenario", "snow_incident_needle", "--no-record"])
    assert rs.main() == 0
    rows_call = next(o for o in order if o[0] == "live_rows.py")
    assert rows_call[2] == "mock-snow"                         # the rows ran on the planted config
    assert c.default == "dead-demo"                            # and the box is left as it was
    assert order[-1][1] == "cleanup"
