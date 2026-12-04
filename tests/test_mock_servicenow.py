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


def test_current_release_close_code_is_accepted(snow):
    rec = snow.store.create("incident", {"short_description": "c"})
    st, body = _http(snow.base_url, "PUT", f"/api/now/table/incident/{rec['sys_id']}",
                     {"state": "7", "close_code": "Solution provided", "close_notes": "n"})
    assert st == 200 and body["result"]["state"] == "7"


def test_seeded_caller_is_found_by_user_name(snow):
    snow.store.ensure_users(["caller.one"])
    snow.store.ensure_users(["caller.one"])                     # idempotent
    st, body = _http(snow.base_url, "GET", "/api/now/table/sys_user?user_name=caller.one")
    assert st == 200 and len(body["result"]) == 1 and len(body["result"][0]["sys_id"]) == 32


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


# ---- the standing mock: persistence, creds, the remote install, the other box's config -------
def test_a_persisted_store_keeps_its_tickets_and_numbering_across_a_restart(tmp_path):
    f = str(tmp_path / "store.json")
    a = M.Store(persist=f)
    r1 = a.create("incident", {"short_description": "kept"})
    rec, _ = a.update("incident", r1["sys_id"], {"short_description": "kept v2"})
    b = M.Store(persist=f)                                    # a restart
    assert b.tables["incident"][r1["sys_id"]]["short_description"] == "kept v2"
    assert b.create("incident", {})["number"] != r1["number"]     # numbering continues, no duplicate INC
    s = M.Store(persist=f)
    sid = next(iter(s.tables["incident"]))
    s.update("incident", sid, {"state": 7, "close_code": "Solved (Permanently)", "close_notes": "x"})
    assert M.Store(persist=f).tables["incident"][sid]["active"] == "false"       # closes persist
    s.create("sn_si_incident", {})
    sir = next(iter(s.tables["sn_si_incident"]))
    s.delete("sn_si_incident", sir)
    assert sir not in M.Store(persist=f).tables.get("sn_si_incident", {})        # deletes persist


def test_a_store_without_persist_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    M.Store().create("incident", {})
    assert list(tmp_path.iterdir()) == []


def test_standing_creds_are_minted_once_and_reused(tmp_path):
    p = tmp_path / "scratch" / "c.json"
    u1, p1 = P.standing_creds(p)
    assert (u1, p1) == P.standing_creds(p) and len(p1) >= 20
    assert oct(p.stat().st_mode & 0o777) == "0o600"


ENV = {"MOCK_SSH": "root@mock.example.com", "MOCK_SSH_PORT": "2222", "MOCK_PUBLIC_URL": "https://mock.example.com:8443"}


def test_standing_up_installs_a_unit_on_the_named_host_and_points_the_config_at_the_public_url(tmp_path):
    r, c = _Runner(), _Cfg()
    assert P.mock_standing("mock-standing-up", env=ENV, runner=r, for_client=c, creds_path=tmp_path / "c.json") == 0
    kinds = [x[0] for x in r.cmds]
    assert kinds == ["ssh", "scp", "ssh"]
    assert all("mock.example.com" in " ".join(x) for x in r.cmds) and "-p" in r.cmds[0] and "-P" in r.cmds[1]
    assert not any("mock_snow/" in " ".join(x) or "127.0.0.1" in x[-1] for x in r.cmds[:2])
    (connector, cfg, name, default), = c.upserts
    assert (connector, name, default) == ("servicenow", "mock-snow", False)
    assert cfg["server_url"] == "https://mock.example.com:8443"                  # the LXC, not the box's loopback
    assert cfg["password"] == P.standing_creds(tmp_path / "c.json")[1]


def test_standing_restart_reuses_the_credentials(tmp_path):
    cs = [_Cfg(), _Cfg()]
    for c in cs:
        P.mock_standing("mock-standing-up", env=ENV, runner=_Runner(), for_client=c, creds_path=tmp_path / "c.json")
    assert cs[0].upserts[0][1]["password"] == cs[1].upserts[0][1]["password"]


def test_standing_up_without_a_configured_host_refuses_before_sending_anything():
    r = _Runner()
    with pytest.raises(P.PlanterError, match="MOCK_SSH"):
        P.mock_standing("mock-standing-up", env={}, runner=r)
    assert r.cmds == []
    with pytest.raises(P.PlanterError, match="https"):
        P.mock_standing("mock-standing-up", env={**ENV, "MOCK_PUBLIC_URL": "http://x"}, runner=r, for_client=_Cfg())
    assert r.cmds == []


def test_standing_up_fails_when_the_for_box_config_is_not_available(tmp_path):
    assert P.mock_standing("mock-standing-up", env=ENV, runner=_Runner(), for_client=_Cfg("Disconnected"),
                           creds_path=tmp_path / "c.json") == 1


def test_standing_up_stops_when_the_unit_does_not_start(tmp_path):
    c = _Cfg()
    assert P.mock_standing("mock-standing-up", env=ENV, runner=_Runner(rc=1), for_client=c,
                           creds_path=tmp_path / "c.json") == 1
    assert c.upserts == []


def test_standing_down_removes_the_unit_but_keeps_the_store():
    r = _Runner()
    assert P.mock_standing("mock-standing-down", env=ENV, runner=r) == 0
    cmd = r.cmds[0][-1]
    assert "disable --now" in cmd and "mock_snow_store" not in cmd


def test_the_gates_mock_down_does_not_touch_the_standing_mock():
    gate = P.mock_down_script()
    assert P.STANDING_UNIT not in gate and P.STANDING_DIR not in gate
    assert f"~/{P.MOCK_DIR}" not in P.standing_remove_script()
    assert P.STANDING_UNIT not in P.mock_up_script(18443, "u", "p")


def test_the_install_script_writes_a_unit_with_restart_and_a_private_password_file(tmp_path, monkeypatch):
    """Run the real script text with fake systemctl/openssl: the unit and env file it writes."""
    import os
    import stat
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("systemctl", "openssl"):
        (bin_ / name).write_text("#!/bin/sh\n[ \"$1\" = is-active ] && echo active\nexit 0\n")
        (bin_ / name).chmod(0o755)
    units, work = tmp_path / "units", tmp_path / "opt"
    units.mkdir()
    work.mkdir()
    monkeypatch.setattr(P, "UNIT_DIR", str(units))
    monkeypatch.setattr(P, "STANDING_DIR", str(work))
    out = subprocess.run(["bash", "-c", P.standing_install_script(443, "mock-user", "pw-123")],
                         env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    unit = (units / f"{P.STANDING_UNIT}.service").read_text()
    assert "Restart=always" in unit and "WantedBy=multi-user.target" in unit
    assert "--port 443 --tls" in unit and "--persist" in unit and "pw-123" not in unit   # the password is not in the unit
    env = work / "env"
    assert env.read_text() == "MOCK_SNOW_PASSWORD=pw-123\n"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_standing_port_comes_from_the_env_when_set(tmp_path):
    r = _Runner()
    env = {**ENV, "MOCK_STANDING_PORT": "18444"}
    assert P.mock_standing("mock-standing-up", env=env, runner=r, creds_path=tmp_path / "c.json") == 0
    assert "18444" in r.cmds[-1][-1]
    r2 = _Runner()
    P.mock_standing("mock-standing-up", env=ENV, runner=r2, creds_path=tmp_path / "c.json")
    assert "18444" not in r2.cmds[-1][-1] and "443" in r2.cmds[-1][-1]


def test_the_for_lookup_ignores_the_box_env_loaded_in_this_process():
    seen = {}

    class _Out:
        returncode, stdout = 0, "/envs/.env.other\n"

    def run(argv, **kw):
        seen.update(kw["env"])
        return _Out()

    path = P.env_file_for("other", runner=run, env={"FSR_BASE_URL": "https://box.example.com", "HOME": "/h"})
    assert path == "/envs/.env.other"
    assert "FSR_BASE_URL" not in seen and seen["HOME"] == "/h"


# -- browser pages ---------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # noqa: ANN002, ANN003
        return None


def _browser(base):
    """An opener that keeps no cookies and follows no redirects: each call shows one response."""
    return urllib.request.build_opener(_NoRedirect)


def _open(opener, url, data=None, cookie=None):
    req = urllib.request.Request(url, data=data)
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        r = opener.open(req)
    except urllib.error.HTTPError as e:
        r = e
    return r.status if hasattr(r, "status") else r.code, dict(r.headers), r.read().decode()


def _login(base, user=USER, password=PASSWORD, nxt=""):
    from urllib.parse import urlencode
    body = urlencode({"user_name": user, "user_password": password, "next": nxt}).encode()
    return _open(_browser(base), f"{base}/login.do", data=body)


def test_ui_pages_need_a_login(snow):
    b = snow.base_url
    st, h, _ = _open(_browser(b), f"{b}/incident_list.do")
    assert st == 302 and h["Location"].startswith("/login.do?next=")
    st, _, page = _open(_browser(b), f"{b}/login.do")
    assert st == 200 and "name='user_password'" in page


def test_ui_wrong_password_stays_on_login(snow):
    st, h, page = _login(snow.base_url, password="wrong")
    assert st == 200 and "invalid" in page and "Set-Cookie" not in h


def test_ui_login_list_and_form_show_the_incident_and_its_notes(snow):
    store, b = snow.store, snow.base_url
    rec = store.create("incident", {"short_description": "C2 beacon <script>", "work_notes": "isolated host"})
    store.update("incident", rec["sys_id"], {"work_notes": "blocked 203.0.113.9"})
    st, h, _ = _login(b, nxt=f"/incident.do?sys_id={rec['sys_id']}")
    assert st == 302 and h["Location"] == f"/incident.do?sys_id={rec['sys_id']}"
    cookie = h["Set-Cookie"].split(";")[0]
    st, _, page = _open(_browser(b), f"{b}/incident_list.do", cookie=cookie)
    assert st == 200 and rec["number"] in page and "C2 beacon &lt;script&gt;" in page and "<script>" not in page
    st, _, page = _open(_browser(b), f"{b}{h['Location']}", cookie=cookie)
    assert st == 200 and "isolated host" in page and "blocked 203.0.113.9" in page and "New" in page
    st, h2, _ = _open(_browser(b), f"{b}/logout.do", cookie=cookie)
    assert st == 302 and _open(_browser(b), f"{b}/incident_list.do", cookie=cookie)[0] == 302


def test_ui_login_ignores_an_offsite_next(snow):
    st, h, _ = _login(snow.base_url, nxt="//evil.example/x")
    assert st == 302 and h["Location"] == "/incident_list.do"


def test_ui_does_not_open_the_api_to_a_browser_session(snow):
    st, h, _ = _login(snow.base_url)
    cookie = h["Set-Cookie"].split(";")[0]
    assert _open(_browser(snow.base_url), f"{snow.base_url}/api/now/table/incident", cookie=cookie)[0] == 401
