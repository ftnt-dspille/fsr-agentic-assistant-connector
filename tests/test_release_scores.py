"""release_scores: the recorded row is derived from live_rows results, and
carries no box details (P3)."""
import json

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
