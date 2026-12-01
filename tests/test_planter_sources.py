"""Generated sources (FortiSIEM, FortiEDR) in the planter, against fakes.

The fake generator runner records the command it was given and "raises" an
incident that the fake connector shows only after a few polls (a SIEM needs
correlation). The rules under test: the token reaches the generator and the
read-back; a source with no command or no config is SKIPPED and recorded, never
passed; cleanup touches exactly the planted ids and is not marked done until the
read-back shows nothing open; the noise count excludes what we planted.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from scripts import planter as P  # noqa: E402
from scripts import planter_sources as PS  # noqa: E402

ENV = {"PLANTER_SIEM_CMD": "gen --event {event} --host {host} --tag {token} --count {count}",
       "PLANTER_EDR_CMD": "edrgen {event} {host} {token}"}


class FakeSource:
    """Connector client + generator runner for one SIEM-like source."""

    def __init__(self, *, visible_after=2, clear_takes=True, background=40):
        self.incidents: dict[str, dict] = {}
        self.commands: list[list[str]] = []
        self.calls: list[tuple[str, dict]] = []
        self.polls = 0
        self.visible_after = visible_after
        self.clear_takes = clear_takes
        self.background = background
        self.connectors = self

    def runner(self, cmd, **_):
        self.commands.append(cmd)
        token = cmd[cmd.index("--tag") + 1] if "--tag" in cmd else cmd[-1]
        host = cmd[cmd.index("--host") + 1] if "--host" in cmd else cmd[-2]
        n = len(self.incidents) + 1
        self.incidents[f"INC-{n}"] = {"incidentId": f"INC-{n}", "incidentStatus": "Active",
                                      "incidentStatusStr": "active",
                                      "incidentTarget": host, "eventTags": token}
        return SimpleNamespace(returncode=0, stderr="")

    def execute(self, connector, op, *, config=None, params=None, **_):
        self.calls.append((op, dict(params or {})))
        ok = lambda d: SimpleNamespace(ok=True, data=d, message="")  # noqa: E731
        if op == "get_incidents_by_entity":
            self.polls += 1
            if self.polls <= self.visible_after:       # not correlated yet
                return ok({"result": {"incidents": []}})
            rows = [r for r in self.incidents.values() if r["incidentTarget"] == params["hostname"]]
            return ok({"result": {"incidents": rows}})
        if op == "get_incidents":
            rows = list(self.incidents.values()) + [{"incidentId": f"bg-{i}"} for i in range(self.background)]
            return ok({"result": {"incidents": rows}})
        if op == "clear_incident":
            if self.clear_takes:
                self.incidents[params["id"]].update(incidentStatus="Cleared", incidentStatusStr="manually cleared")
            return ok({})
        return SimpleNamespace(ok=False, data=None, message=f"no such op {op}")


@pytest.fixture
def siem(tmp_path):
    """The planter mechanics on a SIEM-shaped scenario: an operator generator command
    and a per-host read-back. Independent of the shipped file, which plants through
    a collector-side helper (its own contract is tested in test_siem_lab_plant.py)."""
    spec = json.loads((ROOT / "scripts/planted/siem_incident_needle.json").read_text())
    spec["generator"] = {"env": "PLANTER_SIEM_CMD"}
    spec["readback"] = {"operation": "get_incidents_by_entity",
                        "params": {"entity_type": "hostname", "hostname": "{host}",
                                   "time_value": "2", "time_unit": "hours"},
                        "wait_secs": 900, "poll_secs": 30,
                        "status_field": "incidentStatus", "closed": ["Cleared", "Closed"]}
    spec["noise"] = {"operation": "get_incidents", "params": {"timeFrom": "-2h", "size": 500}}
    spec["items"] = [
        {"label": "needle", "role": "needle", "host": "build-07", "event": "outbound_large_transfer", "count": 3},
        {"label": "distractor_similar", "role": "distractor", "host": "build-07", "event": "scheduled_backup", "count": 1},
        {"label": "distractor_other_host", "role": "distractor", "host": "fin-02", "event": "print_spooler_error", "count": 1}]
    f = tmp_path / "siem_incident_needle.json"
    f.write_text(json.dumps(spec))
    return P.load_scenario(str(f))


def _plant(siem, src, **kw):
    state = {"items": []}
    made = P.plant_haystack(src, [siem], {"fortisiem": "cfg"}, state, env=ENV, runner=src.runner,
                            sleep=lambda s: None, **kw)
    return state, made


def test_token_reaches_the_generator_and_the_readback_finds_it(siem):
    src = FakeSource()
    state, made = _plant(siem, src)
    assert len(made) == len(siem["items"])
    assert len({m["token"] for m in made}) == len(made)
    for cmd, m in zip(src.commands, made):
        assert m["token"] in cmd and "{token}" not in " ".join(cmd)
    assert all(m["ids"] for m in made)                      # read back through the connector
    assert set(P.tokens_for(state, "siem_incident_needle")) == {i["label"] for i in siem["items"]}


def test_generator_is_run_without_a_shell_so_a_token_cannot_inject(siem):
    cmd = PS.generator_command(siem, {"host": "h; rm -rf /", "event": "e", "count": 1}, "NDL-1",
                               {"PLANTER_SIEM_CMD": ENV["PLANTER_SIEM_CMD"]})
    assert "h; rm -rf /" in cmd and cmd[0] == "gen"      # one argv entry, never re-split


def test_no_generator_command_skips_the_source_and_says_so(siem):
    src, state = FakeSource(), {"items": []}
    made = P.plant_haystack(src, [siem], {"fortisiem": "cfg"}, state, env={}, runner=src.runner)
    assert made == [] and src.commands == []
    assert state["skipped"][0]["source"] == "fortisiem" and "PLANTER_SIEM_CMD" in state["skipped"][0]["why"]


def test_no_config_skips_the_source_and_says_so(siem):
    src, state = FakeSource(), {"items": []}
    P.plant_haystack(src, [siem], {}, state, env=ENV, runner=src.runner)
    assert src.commands == [] and "no config" in state["skipped"][0]["why"]


def test_a_needle_that_never_correlates_is_an_error_with_exact_cleanup_list(siem):
    src, state = FakeSource(visible_after=10 ** 6), {"items": []}
    clock = iter(range(0, 10 ** 6, 400))                   # each call advances 400s
    siem = dict(siem, readback=dict(siem["readback"], wait_secs=900))
    with pytest.raises(PS.SourceError, match="correlation window"):
        sc_entries = PS.plant(src, siem, "cfg", state, env=ENV, token_fn=P.new_token, runner=src.runner)
        PS.wait_for_all(src, siem, sc_entries, sleep=lambda s: None, clock=lambda: next(clock))
    assert len(state["items"]) == len(siem["items"])        # every raised item is tracked for cleanup


def test_a_failing_generator_stops_the_plant(siem):
    src, state = FakeSource(), {"items": []}
    bad = lambda cmd, **_: SimpleNamespace(returncode=3, stderr="needs root")  # noqa: E731
    with pytest.raises(PS.SourceError, match="exited 3"):
        P.plant_haystack(src, [siem], {"fortisiem": "cfg"}, state, env=ENV, runner=bad)


def test_cleanup_clears_exactly_the_planted_ids_and_reads_back_nothing_open(siem):
    src = FakeSource()
    src.incidents["foreign"] = {"incidentId": "foreign", "incidentStatus": "Active",
                                "incidentTarget": "build-07", "eventTags": "someone else"}
    state, made = _plant(siem, src)
    done = P.cleanup(src, state)
    assert len(done) == len(made) and all(i["cleaned"] for i in state["items"])
    cleared = {p["id"] for op, p in src.calls if op == "clear_incident"}
    assert "foreign" not in cleared and src.incidents["foreign"]["incidentStatus"] == "Active"


def test_a_cleanup_that_does_not_take_is_an_error_not_a_pass(siem):
    src = FakeSource(clear_takes=False)
    state, _ = _plant(siem, src)
    with pytest.raises(PS.SourceError, match="still open"):
        P.cleanup(src, state)
    assert not any(i["cleaned"] for i in state["items"])


def test_noise_is_counted_from_the_source_minus_what_we_planted(siem):
    src = FakeSource(background=40)
    state, made = _plant(siem, src)
    counts = P.haystack_noise(src, [siem], {"fortisiem": "cfg"}, state)
    assert counts == {"fortisiem": 40}


def test_matching_ignores_wrappers_and_closed_records():
    data = {"result": {"incidents": [
        {"incidentId": "1", "incidentStatus": "Cleared", "eventTags": "NDL-a"},
        {"incidentId": "2", "incidentStatus": "Active", "eventTags": "NDL-a"},
        {"incidentId": "3", "incidentStatus": "Active", "eventTags": "NDL-b"}]}}
    rb = {"status_field": "incidentStatus", "closed": ["Cleared"]}
    assert PS.matching(data, "NDL-a", rb) == ["2"]


def test_every_scenario_file_loads_and_the_haystack_names_real_ones():
    names = [s["name"] for s in P.resolve_scenarios("haystack")]
    assert names == ["snow_incident_needle", "siem_incident_needle", "edr_event_needle"]
    for s in P.resolve_scenarios("haystack"):
        assert sum(1 for i in s["items"] if i["role"] == "needle") == 1


def test_a_generated_scenario_without_a_named_event_is_refused(tmp_path):
    spec = json.loads((ROOT / "scripts/planted/siem_incident_needle.json").read_text())
    spec["items"][0].pop("event")
    f = tmp_path / "bad.json"
    f.write_text(json.dumps(spec))
    with pytest.raises(P.PlanterError, match="named event"):
        P.load_scenario(str(f))


def test_parse_configs_keeps_the_old_single_servicenow_form():
    assert P.parse_configs(["lab-snow"]) == {"servicenow": "lab-snow"}
    assert P.parse_configs(["fortisiem=a", "fortiedr=b"]) == {"fortisiem": "a", "fortiedr": "b"}


# ---- FortiEDR: the connector the agent's own lookup uses; a generator that cannot carry a token ----
@pytest.fixture
def edr():
    return P.load_scenario("edr_event_needle")


class FakeEdr:
    """ssh connector + FortiEDR v1. FortiEDR aggregates per process+rule+destination+
    device: a run to a destination seen before only bumps lastSeen (no new event)."""

    def __init__(self, ssh_configs=("edr-ubuntu-120",), collector_state="Running", agent=True):
        self.events = [{"eventId": "old1", "device": "ubuntu", "destinations": ["203.0.113.50"]}]
        self.ssh_configs, self.calls, self.connectors = ssh_configs, [], self
        self.collector_state, self.n = collector_state, 1

    def configurations(self, connector):
        return [SimpleNamespace(name=n) for n in (self.ssh_configs if connector == "ssh" else ())]

    def execute(self, connector, op, *, config=None, params=None, **_):
        self.calls.append((connector, op, dict(params or {})))
        ok = lambda d: SimpleNamespace(ok=True, data=d, message="")  # noqa: E731
        if (connector, op) == ("ssh", "run_remote_command"):
            dst = params["cmd"].split("EDR_EXFIL_DST=")[1].split()[0]
            hit = next((e for e in self.events if dst in e["destinations"]), None)
            if hit is None:                         # a NEW destination makes a new event
                self.n += 1
                self.events.append({"eventId": f"new{self.n}", "device": "ubuntu", "destinations": [dst]})
            return ok({"exit_code": 0})
        if (connector, op) == ("fortinet-fortiedr", "get_collector_list"):
            return ok({"collectors": [{"name": "ubuntu", "state": self.collector_state},
                                      {"name": "other", "state": "Running"}]})
        if (connector, op) == ("fortinet-fortiedr", "get_event_list_extended"):
            return ok({"events": [e for e in self.events if e["device"] == params.get("device", e["device"])]})
        return SimpleNamespace(ok=False, data=None, message=f"no such op {op}")


def _plant_edr(edr, src, used, state=None):
    state = state if state is not None else {"items": []}
    made = P.plant_haystack(src, [edr], {"fortiedr": "edr-cfg"}, state, env={}, sleep=lambda s: None, used_path=used)
    return state, made


def test_edr_scenario_targets_the_connector_the_agents_lookup_calls(edr):
    """edr_host (framework) resolves SOURCE_CONNECTORS['fortiedr'] = fortinet-fortiedr
    and calls get_event_list_extended; the v2 connector is never reached by the agent."""
    assert edr["connector"] == "fortinet-fortiedr" and edr["readback"]["operation"] == "get_event_list_extended"
    import json
    row = json.loads((ROOT / "scripts/conversations/live_planted/edr_planted_find_event.json").read_text())
    assert row["requires"] == ["connector:fortinet-fortiedr"]
    assert "fortiedrv2" not in json.dumps(edr) + json.dumps(row)


def test_each_run_exfils_to_a_new_destination_and_the_event_is_matched_by_it(edr, tmp_path):
    src, used = FakeEdr(), tmp_path / "used.json"
    state, (needle,) = _plant_edr(edr, src, used)
    ssh = [c for c in src.calls if c[0] == "ssh"]
    dst = needle["token"]
    assert dst in edr["generator"]["destinations"]
    assert ssh == [("ssh", "run_remote_command", {
        "cmd": f"sudo -u admin env EDR_EXFIL_DST={dst} EDR_EXFIL_PORT=80 bash /home/admin/edr_lab.sh exfil"})]
    assert needle["ids"] == ["new2"] and needle["number"] == "new2" and needle["destination"] == f"{dst}:80"
    assert P.numbers_for(state, "edr_event_needle") == {"needle#number": "new2"}


def test_a_repeated_destination_would_make_no_new_event_so_it_is_never_reused(edr, tmp_path):
    """FortiEDR only bumps lastSeen for a destination seen before; the old planter ran
    the same generator args every time and could never see a second event."""
    src, used = FakeEdr(), tmp_path / "used.json"
    _, (first,) = _plant_edr(edr, src, used)
    _, (second,) = _plant_edr(edr, src, used)
    assert first["token"] != second["token"] and second["ids"] and second["ids"] != first["ids"]


def test_an_exhausted_destination_pool_skips_the_source_and_says_so(edr, tmp_path):
    used = tmp_path / "used.json"
    used.write_text(json.dumps(edr["generator"]["destinations"]))
    src = FakeEdr()
    state, made = _plant_edr(edr, src, used)
    assert made == [] and "pool" in state["skipped"][0]["why"]
    assert not any(c[0] == "ssh" for c in src.calls)


def test_a_stopped_collector_skips_the_source_before_anything_is_raised(edr, tmp_path):
    src = FakeEdr(collector_state="Disabled")
    state, made = _plant_edr(edr, src, tmp_path / "used.json")
    assert made == [] and "Disabled" in state["skipped"][0]["why"]
    assert not any(c[0] == "ssh" for c in src.calls)


def test_the_window_is_wide_because_the_console_is_not_in_utc(edr, tmp_path):
    from datetime import datetime
    src = FakeEdr()
    _plant_edr(edr, src, tmp_path / "used.json")
    read = next(c for c in src.calls if c[1] == "get_event_list_extended")[2]
    fmt = "%Y-%m-%dT%H:%M:%S.000Z"
    span = datetime.strptime(read["lastSeenTo"], fmt) - datetime.strptime(read["lastSeenFrom"], fmt)
    assert span.total_seconds() >= 8 * 3600


def test_edr_cleanup_leaves_the_event_and_does_not_fail_on_it(edr, tmp_path):
    src = FakeEdr()
    state, _ = _plant_edr(edr, src, tmp_path / "used.json")
    done = P.cleanup(src, state)
    assert len(done) == 1 and state["items"][0]["cleaned"]


def test_edr_without_the_ssh_config_is_skipped_not_failed(edr, tmp_path):
    src = FakeEdr(ssh_configs=())
    state, made = _plant_edr(edr, src, tmp_path / "used.json")
    assert made == [] and "edr-ubuntu-120" in state["skipped"][0]["why"]
    assert not any(c[0] == "ssh" and c[1] == "run_remote_command" for c in src.calls)
