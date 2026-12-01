"""The collector-side S1 SIEM helper and the shipped scenario that drives it.

The helper writes one Windows-agent event whose incident host is
`<host>-<token>.example.com`, so the per-run token reaches the incident title and
host name the connector returns while the host a question names is still a prefix.
Rules under test: the token and host land where the incident reads them; every
event the scenario names exists; the scenario's command and the helper's command
line agree on argument order; timestamps use the machine's own UTC offset (a wrong
offset puts the event in the past); the shipped scenario plants, reads back through
`get_incidents` and cleans up against a fake shaped like the real connector answer.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from scripts import planter as P  # noqa: E402
from scripts import planter_sources as PS  # noqa: E402
from scripts import siem_lab_plant as H  # noqa: E402

TOKEN = "NDL-0123456789ab"
NOW = 1_800_000_000.0


@pytest.fixture
def scenario():
    return P.load_scenario("siem_incident_needle")


def test_the_incident_host_carries_the_token_after_the_host_a_question_names():
    line = H.build_payload("sharpldap", "build-07", TOKEN, NOW)
    name = f"build-07-{TOKEN}.example.com"
    assert line.split()[1] == name                       # the syslog header host
    assert f"<Computer>{name}</Computer>" in line         # the field the incident reads
    assert "@@" not in line


@pytest.mark.parametrize("event,needle", [("sharpldap", "SharpLdapWhoami.exe"), ("adfind", "AdFind.exe"),
                                          ("dsquery", "dsquery.exe")])
def test_each_event_names_its_own_tool(event, needle):
    assert needle in H.build_payload(event, "h", TOKEN, NOW)


def test_the_helper_source_is_ascii_so_it_survives_any_box_encoding():
    assert (ROOT / "scripts/siem_lab_plant.py").read_text(encoding="utf-8").isascii()
    assert "®" in H.build_payload("dsquery", "h", TOKEN, NOW)      # sent as UTF-8, written as an escape


def test_an_unknown_event_is_refused():
    with pytest.raises(SystemExit, match="unknown event"):
        H.build_payload("mimikatz", "h", TOKEN, NOW)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_timestamps_use_the_machines_own_utc_offset(monkeypatch):
    """The first hand-made event was stamped -0500 from a UTC-6 clock: an hour in the past."""
    monkeypatch.setenv("TZ", "Etc/GMT+6")                  # UTC-6
    time.tzset()
    try:
        line = H.build_payload("sharpldap", "h", TOKEN, NOW)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert line.startswith(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(NOW - 6 * 3600)) + "-0600")
    assert '[timeZone]="-0600"' in line


def test_the_scenario_command_and_the_helper_agree_on_argument_order(scenario, capsys):
    cmd = shlex.split(scenario["generator"]["params"]["cmd"])
    assert Path(cmd[1]).name == "siem_lab_plant.py"       # installed under its repo name
    for item in scenario["items"]:
        argv = shlex.split(scenario["generator"]["params"]["cmd"].format(
            event=item["event"], host=item["host"], token=TOKEN))[2:]
        assert H.main(argv + ["--print"]) == 0
        out = capsys.readouterr().out
        assert f"{item['host']}-{TOKEN}.example.com" in out, item


def test_every_event_the_scenario_names_exists_and_the_needle_is_one_of_a_kind(scenario):
    assert {i["event"] for i in scenario["items"]} <= set(H.EVENTS)
    assert [i["event"] for i in scenario["items"] if i["role"] == "needle"] == ["sharpldap"]
    assert len({i["event"] for i in scenario["items"]}) == len(scenario["items"])   # each kind is told apart by rule


def test_the_row_asks_about_the_tool_never_the_exact_host_or_the_token():
    """A host query is an exact match and the token lives in the host name, so the
    question names the tool; it must not leak the token either."""
    row = json.loads((ROOT / "scripts/conversations/live_planted/siem_planted_find_incident.json").read_text())
    ask = row["steps"][0]["user"]
    assert "SharpLdapWhoami" in ask and "build-07" not in ask and "NDL-" not in ask


# ---- the shipped scenario end to end, against a fake shaped like the real connector answer ----
class FakeCollector:
    """ssh connector + FortiSIEM v2. Incident records have the real shape: an integer
    `incidentId`, `incidentStatusStr` ('active', then 'manually cleared'), and the
    host only inside the title and a nested `hostName`."""

    def __init__(self, ssh_configs=("fsm-collector-120",), background=40):
        self.ssh_configs, self.background, self.connectors = ssh_configs, background, self
        self.incidents: dict[int, dict] = {}
        self.commands: list[list[str]] = []
        self.reads: list[dict] = []

    def configurations(self, connector):
        return [SimpleNamespace(name=n) for n in (self.ssh_configs if connector == "ssh" else ())]

    def execute(self, connector, op, *, config=None, params=None, **_):
        ok = lambda d: SimpleNamespace(ok=True, data=d, message="")  # noqa: E731
        if (connector, op) == ("ssh", "run_remote_command"):
            argv = shlex.split(params["cmd"])
            self.commands.append(argv)
            _, _, event, host, token = argv
            n = 52000 + len(self.incidents) + 1
            name = H.computer_name(host, token)
            self.incidents[n] = {"incidentId": n, "incidentStatus": 0, "incidentStatusStr": "active",
                                 "incidentTitle": f"{event} execution on {name}", "incidentTarget": {"hostName": name}}
            return ok({"exit_code": 0})
        if (connector, op) == ("fortinet-fortisiemv2", "get_incidents"):
            self.reads.append(dict(params))
            rows = list(self.incidents.values()) + [{"incidentId": i, "incidentStatusStr": "active",
                                                    "incidentTitle": "background"} for i in range(self.background)]
            return ok({"result": {"incidents": rows}})
        if (connector, op) == ("fortinet-fortisiemv2", "clear_incident"):
            self.incidents[int(params["id"])].update(incidentStatus=2, incidentStatusStr="manually cleared")
            return ok({"message": "Successfully cleared specified incident with reason"})
        return SimpleNamespace(ok=False, data=None, message=f"no such op {connector}.{op}")


def _plant(scenario, src):
    state = {"items": []}
    made = P.plant_haystack(src, [scenario], {"fortisiem": "cfg"}, state, env={}, sleep=lambda s: None)
    return state, made


def test_the_shipped_scenario_plants_reads_back_and_cleans_up_through_the_collector(scenario):
    src = FakeCollector()
    src.incidents[1] = {"incidentId": 1, "incidentStatusStr": "active", "incidentTitle": "someone else's, NDL-other"}
    state, made = _plant(scenario, src)
    assert [c[2] for c in src.commands] == ["sharpldap", "adfind", "dsquery"]
    assert [c[3] for c in src.commands] == ["build-07", "build-07", "fin-02"]
    assert all(m["ids"] and m["token"] in c for m, c in zip(made, (" ".join(c) for c in src.commands)))
    assert len({tuple(m["ids"]) for m in made}) == 3                     # each token finds only its own incident
    assert all("timeFrom" in r and "timeTo" in r for r in src.reads)       # get_incidents needs both
    done = P.cleanup(src, state)
    assert len(done) == 3 and all(i["cleaned"] for i in state["items"])
    assert src.incidents[1]["incidentStatusStr"] == "active"             # a foreign incident is untouched


def test_a_missing_ssh_configuration_skips_the_source_and_says_so(scenario):
    src = FakeCollector(ssh_configs=())
    state, made = _plant(scenario, src)
    assert made == [] and "fsm-collector-120" in state["skipped"][0]["why"]


def test_the_real_cleared_wording_counts_as_closed_and_active_does_not(scenario):
    rb = scenario["readback"]
    rec = {"incidentId": 52598, "incidentStatus": 0, "incidentStatusStr": "active",
           "incidentTitle": f"HackTool - SharpLdapWhoami Execution on build-07-{TOKEN}.example.com"}
    assert PS.matching({"result": [rec]}, TOKEN, rb) == ["52598"]
    for cleared in ("manually cleared", "Manually Cleared", "system cleared", "auto cleared"):
        assert PS.matching({"result": [dict(rec, incidentStatusStr=cleared)]}, TOKEN, rb) == [], cleared


def test_the_noise_query_uses_the_parameters_get_incidents_requires(scenario):
    params = scenario["noise"]["params"]
    assert "timeFrom" in params and "timeTo" in params
    src = FakeCollector(background=40)
    state, made = _plant(scenario, src)
    assert P.haystack_noise(src, [scenario], {"fortisiem": "cfg"}, state) == {"fortisiem": 40}
