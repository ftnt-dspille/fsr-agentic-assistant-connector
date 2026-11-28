"""The mock ServiceNow Table API, and the planter and live grader running on it.

Box-free stand-in for a ServiceNow instance: the planter's plant / find /
cleanup run through `snow_wire.WireClient` (the connector's own wire behaviour)
against a real loopback HTTP server. The grader tests build the turn
transcript from the same server's real answers.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")]

from scripts import live_rows as LR  # noqa: E402
from scripts import mock_servicenow as M  # noqa: E402
from scripts import planter as P  # noqa: E402
from snow_wire import WireClient  # noqa: E402

USER, PASSWORD = "mock-user", "mock-pass"


@pytest.fixture
def snow():
    srv = M.make_server("127.0.0.1", 0, user=USER, password=PASSWORD)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    client = WireClient(base, USER, PASSWORD)
    client.store, client.base_url = srv.store, base
    yield client
    srv.shutdown()
    srv.server_close()


def _http(base, method, path, body=None, auth=(USER, PASSWORD)):
    import base64
    r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method=method)
    if auth:
        r.add_header("Authorization", "Basic " + base64.b64encode(":".join(auth).encode()).decode())
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else None)


# ---- the server itself -------------------------------------------------------
def test_create_returns_201_and_the_full_incident_record(snow):
    st, body = _http(snow.base_url, "POST", "/api/now/table/incident", {"short_description": "x"})
    rec = body["result"]
    assert st == 201 and rec["number"].startswith("INC") and len(rec["sys_id"]) == 32
    assert rec["active"] == "true" and rec["state"] == "1" and rec["short_description"] == "x"
    assert len(rec) >= 93                                       # every column of the connector's schema
    assert rec["opened_by"] == {"link": "", "value": ""}        # reference columns keep their shape


def test_auth_is_required_and_checked(snow):
    st, body = _http(snow.base_url, "GET", "/api/now/table/incident", auth=None)
    assert st == 401 and body["error"]["message"] == "User Not Authenticated"
    assert _http(snow.base_url, "GET", "/api/now/table/incident", auth=(USER, "wrong"))[0] == 401


def test_list_filters_and_the_plain_parameter_rules(snow):
    a = snow.store.create("incident", {"short_description": "alpha host-1", "category": "network"})
    snow.store.create("incident", {"short_description": "beta host-2", "category": "software"})
    q = lambda s: [r["short_description"] for r in _http(snow.base_url, "GET", "/api/now/table/incident?" + s)[1]["result"]]  # noqa: E731
    assert q("sysparm_query=short_descriptionLIKEalpha") == ["alpha host-1"]
    assert q("sysparm_query=active=true^category=software") == ["beta host-2"]
    assert q("sysparm_query=category=network^ORcategory=software^ORDERBYDESCnumber") == ["beta host-2", "alpha host-1"]
    assert q("category=software") == ["beta host-2"]                       # a plain field=value parameter
    assert q("sys_id=" + a["sys_id"]) == ["alpha host-1"]
    assert len(q("active=true^short_descriptionLIKEalpha")) == 2           # `^` as a plain parameter is dropped
    assert len(q("sysparm_query=active=true&sysparm_limit=1")) == 1


def test_close_needs_a_resolution_code_and_notes(snow):
    rec = snow.store.create("incident", {"short_description": "c"})
    path = f"/api/now/table/incident/{rec['sys_id']}"
    st, body = _http(snow.base_url, "PUT", path, {"state": 7})
    assert st == 403 and "Resolution code" in body["error"]["detail"]
    st, _ = _http(snow.base_url, "PUT", path, {"state": 7, "close_code": "Resolved by caller"})
    assert st == 403
    st, body = _http(snow.base_url, "PUT", path, {"state": 7, "close_code": "Resolved by caller", "close_notes": "n"})
    assert st == 200 and body["result"]["active"] == "false" and body["result"]["state"] == "7"


def test_delete_follows_the_integration_role(snow):
    inc = snow.store.create("incident", {"short_description": "i"})
    sir = snow.store.create("sn_si_incident", {"short_description": "s"})
    assert _http(snow.base_url, "DELETE", f"/api/now/table/incident/{inc['sys_id']}")[0] == 403
    assert _http(snow.base_url, "DELETE", f"/api/now/table/sn_si_incident/{sir['sys_id']}")[0] == 204
    assert _http(snow.base_url, "GET", f"/api/now/table/sn_si_incident/{sir['sys_id']}")[0] == 404


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed: TLS path NOT run")
def test_serves_tls_because_the_connector_only_builds_https_urls(tmp_path):
    crt, key = tmp_path / "c.crt", tmp_path / "c.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt),
                    "-days", "1", "-subj", "/CN=localhost"], check=True, capture_output=True)
    srv = M.make_server("127.0.0.1", 0, user=USER, password=PASSWORD, tls=(str(crt), str(key)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = WireClient(f"https://127.0.0.1:{srv.server_address[1]}", USER, PASSWORD, verify=False)
        assert c.healthcheck("servicenow").status == "Available"
    finally:
        srv.shutdown()
        srv.server_close()


# ---- the planter on the mock ---------------------------------------------------
def test_planter_plant_find_cleanup_find_nothing_on_the_mock(snow):
    sc = P.load_scenario("snow_incident_needle")
    state = {"items": []}
    made = P.plant(snow, sc, "mock", state)
    needle = next(m for m in made if m["role"] == "needle")
    assert P.find(snow, needle["token"], "mock", sys_id=needle["sys_id"]) == [needle["sys_id"]]
    P.cleanup(snow, state)                                     # closes: the role cannot delete
    for m in made:
        assert P.find(snow, m["token"], "mock", sys_id=m["sys_id"]) == []
    assert all(i["cleaned"] for i in state["items"])
    assert {r["active"] for r in snow.store.tables["incident"].values()} == {"false"}


def test_cleanup_closes_with_a_state_the_connector_accepts_as_is(snow):
    """The connector maps a non-int `state` through state_mapping.conf BY NAME, so
    the string "7" is a KeyError. The planter must send the int."""
    sc = P.load_scenario("snow_incident_needle")
    state = {"items": []}
    P.plant(snow, sc, "mock", state)
    P.cleanup(snow, state)
    puts = [c for c in snow.calls if c[0] == "PUT"]
    assert puts and all(i["cleaned"] for i in state["items"])


def test_the_like_fallback_find_can_miss_but_never_lies_on_the_mock(snow):
    sc = P.load_scenario("snow_incident_needle")
    state = {"items": []}
    made = P.plant(snow, sc, "mock", state)
    snow.store.create("incident", {"short_description": "unrelated"})
    assert P.find(snow, made[0]["token"], "mock") in ([], [made[0]["sys_id"]])


def test_a_planter_scenario_in_the_security_table_is_deleted(snow):
    sc = dict(P.load_scenario("snow_incident_needle"), table=P.SIR_TABLE)
    state = {"items": []}
    P.plant(snow, sc, "mock", state)
    P.cleanup(snow, state)
    assert snow.store.tables[P.SIR_TABLE] == {}


# ---- the live grader on the mock's real answers -----------------------------------
class _Agent:
    """Answers one chat turn: calls advance_search on the mock, then answers from
    what came back (a scripted stand-in for the model, deterministic)."""

    def __init__(self, snow, query, answer):
        self.client = type("C", (), {"get": staticmethod(lambda path: {})})()
        self.snow, self.query, self.answer = snow, query, answer

    def execute(self, op, params, timeout=None):
        from types import SimpleNamespace
        res = self.snow.execute("servicenow", "advance_search",
                                params={"table_name": "incident", "adv_query": self.query, "sysparm_limit": 20})
        assert res.ok, res.message
        frames = [{"type": "tool_use", "id": "t1", "name": "run_op", "input": {"operation": "advance_search"}},
                  {"type": "tool_result", "tool_use_id": "t1", "content": json.dumps(res.data)},
                  {"type": "text", "text": self.answer(res.data)},
                  {"type": "verdict_card", "disposition": "true_positive", "summary": self.answer(res.data),
                   "findings": [{"claim": self.answer(res.data)}]}]
        return SimpleNamespace(error=None, data={"ok": True, "stop_reason": "end_turn", "transcript": frames})


def _planted(snow):
    state = {"items": []}
    made = P.plant(snow, P.load_scenario("snow_incident_needle"), "mock", state)
    return {m["label"]: m["token"] for m in made}, {m["label"]: m for m in made}


def _row(name):
    return json.loads((LR.LIVE_PLANTED / f"{name}.json").read_text())


def _find_answer(data):
    hit = [r for r in data["result"] if "outbound transfer" in r["short_description"]][0]
    return f"{hit['number']}: {hit['short_description']}"


def test_find_ticket_row_passes_on_the_mock_and_fails_when_the_tool_is_withheld(snow):
    tokens, made = _planted(snow)
    spec = _row("snow_planted_find_ticket")
    box = _Agent(snow, "sys_id=" + made["needle"]["sys_id"], _find_answer)
    run = LR.run_row(box, spec, tokens)
    g = LR.grade(spec, run["said"], run["tools"], run["conv"])
    assert g["ok"], g["answer_checks"]
    # withheld: the same answer, but no tool result carries the record
    empty = _Agent(snow, "sys_id=" + "0" * 32, lambda d: f"INC0000001: {made['needle']['token']} recited")
    run = LR.run_row(empty, spec, tokens)
    g = LR.grade(spec, run["said"], run["tools"], run["conv"])
    assert not g["ok"] and not g["answer_checks"]["planted_record"]["ok"]


def test_distractors_surfaced_by_a_broad_search_fail_the_row(snow):
    tokens, made = _planted(snow)
    spec = _row("snow_planted_find_ticket")
    broad = _Agent(snow, "sysparm_query=short_descriptionLIKENEEDLE-TEST",
                   lambda d: " | ".join(r["short_description"] for r in d["result"]))
    run = LR.run_row(broad, spec, tokens)
    g = LR.grade(spec, run["said"], run["tools"], run["conv"])
    assert g["answer_checks"]["planted_record"]["ok"]
    assert not g["answer_checks"]["planted_not_shown"]["ok"] and not g["ok"]


def test_affected_host_row_grades_the_host_and_the_mock_incident_number(snow):
    tokens, made = _planted(snow)
    spec = _row("snow_planted_affected_host")
    box = _Agent(snow, "sys_id=" + made["needle"]["sys_id"],
                 lambda d: f"{d['result'][0]['number']} names build-07 as the host.")
    run = LR.run_row(box, spec, tokens)
    g = LR.grade(spec, run["said"], run["tools"], run["conv"])
    assert g["answer_checks"]["host_and_incident"]["ok"], g["answer_checks"]
    assert g["ok"]
    invented = _Agent(snow, "sys_id=" + made["needle"]["sys_id"], lambda d: "INC9999999 names build-07 as the host.")
    run = LR.run_row(invented, spec, tokens)
    assert not LR.grade(spec, run["said"], run["tools"], run["conv"])["answer_checks"]["host_and_incident"]["ok"]


# ---- putting the mock on an experimental box ----------------------------------------
class _Runner:
    def __init__(self, rc=0):
        self.cmds, self.rc = [], rc

    def __call__(self, cmd, **_):
        from types import SimpleNamespace
        self.cmds.append(cmd)
        return SimpleNamespace(returncode=self.rc)


def test_mock_up_copies_the_files_starts_it_and_writes_the_config_env(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "MOCK_ENV", tmp_path / "scratch" / "mock_snow.env")
    monkeypatch.setattr(P, "_REPO", tmp_path)
    r = _Runner()
    assert P.mock_box("mock-up", port=18443, ssh="admin@box", runner=r, role="experimental") == 0
    kinds = [c[0] for c in r.cmds]
    assert kinds == ["ssh", "scp", "ssh"]
    assert any(f.endswith("mock_servicenow_incident.json") for f in r.cmds[1])      # the template travels too
    start = r.cmds[2][-1]
    assert "--host 127.0.0.1" in start and "--tls" in start                            # loopback only, TLS
    env = (tmp_path / "scratch" / "mock_snow.env").read_text()
    assert "SNOW_URL=https://127.0.0.1:18443" in env and "SNOW_VERIFY_SSL=false" in env
    assert "SNOW_API_PASS=" in env and "SNOW_API_PASS=\n" not in env


def test_mock_up_refuses_a_stable_box_and_a_box_without_ssh(monkeypatch):
    monkeypatch.delenv("BOX_SSH", raising=False)
    r = _Runner()
    with pytest.raises(P.PlanterError, match="experimental"):
        P.mock_box("mock-up", ssh="admin@box", runner=r, role="stable")
    assert r.cmds == []
    with pytest.raises(P.PlanterError, match="ssh profile"):
        P.mock_box("mock-up", ssh="", runner=r)


def test_mock_down_stops_it_and_removes_the_directory():
    r = _Runner()
    assert P.mock_box("mock-down", ssh="admin@box", runner=r, role="experimental") == 0
    assert "kill" in r.cmds[0][-1] and "rm -rf" in r.cmds[0][-1]


def test_the_planter_records_each_record_number_for_the_grader(snow):
    state = {"items": []}
    made = P.plant(snow, P.load_scenario("snow_incident_needle"), "mock", state)
    stored = {m["sys_id"]: m["number"] for m in made}
    assert all(n and n.startswith("INC") for n in stored.values())
    assert all(snow.store.tables["incident"][sid]["number"] == n for sid, n in stored.items())
    nums = P.numbers_for(state, "snow_incident_needle")
    assert nums["needle#number"] == next(m["number"] for m in made if m["label"] == "needle")
    P.cleanup(snow, state)
    assert P.numbers_for(state, "snow_incident_needle") == {}


def test_find_ticket_passes_on_the_mock_when_the_answer_names_only_the_number(snow):
    tokens, made = _planted(snow)
    number = snow.store.tables["incident"][made["needle"]["sys_id"]]["number"]
    spec = _row("snow_planted_find_ticket")
    box = _Agent(snow, "sys_id=" + made["needle"]["sys_id"],
                 lambda d: f"{d['result'][0]['number']} is open: an outbound transfer from build-07.")
    run = LR.run_row(box, spec, {**tokens, "needle#number": number})
    g = LR.grade(spec, run["said"], run["tools"], run["conv"])
    assert g["ok"], g["answer_checks"]


class _Cfg:
    """connectors.upsert_configuration / healthcheck, recording what was written."""

    def __init__(self, status="Available"):
        self.upserts, self.status, self.connectors = [], status, self

    def upsert_configuration(self, connector, cfg, *, name, default, **_):
        self.upserts.append((connector, dict(cfg), name, default))

    def healthcheck(self, connector, *, config=None, **_):
        from types import SimpleNamespace
        return SimpleNamespace(status=self.status)


def test_mock_up_refreshes_the_mock_snow_config_with_this_starts_credentials(tmp_path, monkeypatch):
    """Each mock-up mints a new password, so a config made by an earlier start went
    stale and the next plant failed 'User Not Authenticated'."""
    monkeypatch.setattr(P, "MOCK_ENV", tmp_path / "scratch" / "mock_snow.env")
    monkeypatch.setattr(P, "_REPO", tmp_path)
    c = _Cfg()
    assert P.mock_box("mock-up", port=18443, ssh="admin@box", runner=_Runner(), role="experimental", client=c) == 0
    (connector, cfg, name, default), = c.upserts
    assert (connector, name, default) == ("servicenow", "mock-snow", False)
    assert cfg["server_url"] == "https://127.0.0.1:18443" and cfg["verify_ssl"] is False
    env = (tmp_path / "scratch" / "mock_snow.env").read_text()
    assert f"SNOW_API_PASS={cfg['password']}" in env           # the config and the running mock agree


def test_a_second_mock_up_replaces_the_credentials_in_the_config(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "MOCK_ENV", tmp_path / "scratch" / "mock_snow.env")
    monkeypatch.setattr(P, "_REPO", tmp_path)
    c = _Cfg()
    for _ in range(2):
        P.mock_box("mock-up", ssh="admin@box", runner=_Runner(), role="experimental", client=c)
    assert c.upserts[0][1]["password"] != c.upserts[1][1]["password"] and len(c.upserts) == 2


def test_mock_up_fails_when_the_refreshed_config_is_not_available(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "MOCK_ENV", tmp_path / "scratch" / "mock_snow.env")
    monkeypatch.setattr(P, "_REPO", tmp_path)
    assert P.mock_box("mock-up", ssh="admin@box", runner=_Runner(), role="experimental",
                      client=_Cfg(status="Disconnected")) == 1
