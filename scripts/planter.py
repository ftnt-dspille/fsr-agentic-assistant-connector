#!/usr/bin/env python3
"""Plant, find and clean up "needles" in an external source the agent should find.

A needle is a record carrying a per-run random token. The live grader
(`live_rows`, expectation `planted_token`) then asks whether that token reached
the agent's answer THROUGH A TOOL RESULT, which is the only way a model can know
it. This is the first planter: ServiceNow, through the box's own connector
config (`client.connectors.execute`, the route the agent's `run_op` takes).
It writes only to the lab ServiceNow instance, never to FortiSOAR.

    make plant BOX=<alias> VERB=health
    make plant BOX=<alias> VERB=plant   SCENARIO=snow_incident_needle CONFIG=<config name>
    make plant BOX=<alias> VERB=find    TOKEN=<token>      (omit TOKEN: every planted token)
    make plant BOX=<alias> VERB=cleanup

Verbs:
  health   read-only: every ServiceNow config and its health.
  plant    create each item of the scenario file, record ids in the state file.
  find     search the source for the token(s) through the connector (open
           records only: `active=true`).
  cleanup  remove exactly what the state file lists, then confirm find is empty.
  mock-up / mock-down   start / stop scripts/mock_servicenow.py on an EXPERIMENTAL
           box (loopback, TLS) for runs when no real instance is reachable; mock-up
           writes scratch/mock_snow.env with the values for `make configure
           WHAT=servicenow` (server_url is the box's own loopback).

Cleanup: the connector exposes a delete only for the security-incident table
(`delete_SIR`, hard-wired to it). Any other table is CLOSED instead
(`update_servicenow_incident`), after which the active-only find no longer sees
it.

State file (default scratch/planted_state.json, gitignored): one entry per
planted item, so cleanup is exact and the live grader can read the tokens.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
sys.path.insert(0, str(_REPO))

from scripts import planter_sources as PS  # noqa: E402  (FortiSIEM / FortiEDR generators)

SCENARIO_DIR = _HERE / "planted"
DEFAULT_STATE = _REPO / "scratch" / "planted_state.json"
CONNECTOR = "servicenow"
SIR_TABLE = "sn_si_incident"
# An int: the connector maps a NON-int `state` through its state_mapping.conf by
# NAME ("Closed"), so the string "7" is a KeyError there (seen on connector 3.7.0).
CLOSED_STATE = 7
TEST_LABEL = "NEEDLE-TEST"
CLOSE_CODES = ("Resolved by caller", "Solved (Permanently)", "Solved (Work Around)")


class PlanterError(RuntimeError):
    pass


# ---------------------------------------------------------------- scenario ---
def load_scenario(name_or_path: str) -> dict:
    p = Path(name_or_path)
    if not p.exists():
        p = SCENARIO_DIR / f"{name_or_path}.json"
    if not p.exists():
        raise PlanterError(f"no scenario {name_or_path!r} (looked in {SCENARIO_DIR})")
    spec = json.loads(p.read_text())
    items = spec.get("items") or []
    if not items or not any(i.get("role") == "needle" for i in items):
        raise PlanterError(f"{p.name}: needs items, at least one with role 'needle'")
    labels = [i.get("label") for i in items]
    if len(set(labels)) != len(labels) or not all(labels):
        raise PlanterError(f"{p.name}: item labels must be unique and non-empty")
    spec.setdefault("source", CONNECTOR)
    if PS.is_generated(spec):
        for key in ("connector", "generator", "readback"):
            if not spec.get(key):
                raise PlanterError(f"{p.name}: a generated source needs {key!r}")
        for i in items:
            if not i.get("host") or not i.get("event"):
                raise PlanterError(f"{p.name}: item {i['label']!r} needs a host and a named event")
        return spec
    for i in items:
        if TEST_LABEL not in str(i.get("short_description", "")):
            raise PlanterError(f"{p.name}: item {i['label']!r} must carry {TEST_LABEL} "
                               f"in short_description (a planted record is clearly a test)")
        if "{token}" not in str(i.get("short_description", "")):
            raise PlanterError(f"{p.name}: item {i['label']!r} has no {{token}} to find it by")
    return spec


def new_token() -> str:
    return "NDL-" + secrets.token_hex(6)


# ------------------------------------------------------------------- state ---
def load_state(path: Path | str = DEFAULT_STATE) -> dict:
    p = Path(path)
    if not p.exists():
        return {"items": []}
    return json.loads(p.read_text())


def save_state(state: dict, path: Path | str = DEFAULT_STATE) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=1))


def tokens_for(state: dict, scenario: str) -> dict[str, str]:
    """{label: token} of the newest uncleaned plant of `scenario`, for the live
    grader. Empty when nothing is planted."""
    out: dict[str, str] = {}
    for it in state.get("items", []):
        if it.get("scenario") == scenario and not it.get("cleaned"):
            out[it["label"]] = it["token"]
    return out


def numbers_for(state: dict, scenario: str) -> dict[str, str]:
    """{"<label>#number": record number} of the uncleaned plants that have one
    (a ServiceNow incident gets its INC number from the source), for the grader."""
    return {f"{it['label']}#number": it["number"] for it in state.get("items", [])
            if it.get("scenario") == scenario and not it.get("cleaned") and it.get("number")}


def field_of(data: Any, sys_id: str, key: str) -> str | None:
    """`key` of the record with `sys_id` in a connector result, if it is there."""
    def walk(o: Any) -> str | None:
        if isinstance(o, dict):
            if o.get("sys_id") == sys_id and isinstance(o.get(key), str) and o[key]:
                return o[key]
            for x in o.values():
                r = walk(x) if isinstance(x, (dict, list)) else None
                if r:
                    return r
        elif isinstance(o, list):
            for x in o:
                r = walk(x)
                if r:
                    return r
        return None
    return walk(data)


# --------------------------------------------------------------- connector ---
def _run(client: Any, op: str, params: dict, config: str) -> Any:
    res = client.connectors.execute(CONNECTOR, op, config=config, params=params)
    if not getattr(res, "ok", False):
        raise PlanterError(f"{op} failed: {str(getattr(res, 'message', '') or res)[:300]}")
    return res.data


def sys_ids_in(data: Any) -> list[str]:
    """Every `sys_id` in a connector result, in order, de-duplicated. The
    connector wraps the ServiceNow body differently per operation, so walk it."""
    found: list[str] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            v = o.get("sys_id")
            if isinstance(v, str) and v and v not in found:
                found.append(v)
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(data)
    return found


def _records_with(data: Any, token: str) -> list[str]:
    """sys_ids of the records in `data` whose own fields mention `token`."""
    out: list[str] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            sid = o.get("sys_id")
            if isinstance(sid, str) and sid and token in json.dumps(o, default=str) \
                    and sid not in out:
                out.append(sid)
            for x in o.values():
                if isinstance(x, (dict, list)):
                    walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(data)
    return out


def health(client: Any) -> list[dict]:
    """Read-only: [{config, default, status, message}] for every ServiceNow config."""
    out = []
    for cf in client.connectors.configurations(CONNECTOR):
        try:
            h = client.connectors.healthcheck(CONNECTOR, config=cf.config_id)
            status, msg = h.status, str(h.message or "")
        except Exception as e:  # noqa: BLE001 -- a failed check is a finding
            status, msg = "error", f"{type(e).__name__}: {e}"
        out.append({"config": cf.name, "default": bool(cf.default),
                    "status": status, "message": msg[:200]})
    return out


def plant(client: Any, scenario: dict, config: str, state: dict) -> list[dict]:
    """Create every item; record each in `state` right after it exists so a
    failure halfway still leaves cleanup an exact list."""
    table = scenario.get("table", "incident")
    made = []
    for item in scenario["items"]:
        token = new_token()
        value = {k: str(v).replace("{token}", token) for k, v in item.items()
                 if k in ("short_description", "description", "category", "urgency",
                          "impact", "severity")}
        data = _run(client, "create_new_record", {"table_name": table, "value": value}, config)
        ids = sys_ids_in(data)
        if not ids:
            raise PlanterError(f"create_new_record for {item['label']!r} returned no sys_id; "
                               f"cannot track it for cleanup")
        entry = {"scenario": scenario["name"], "label": item["label"], "role": item["role"],
                 "token": token, "table": table, "sys_id": ids[0], "config": config,
                 "source": scenario.get("source", CONNECTOR),
                 "number": field_of(data, ids[0], "number"),
                 "cleaned": False}
        state["items"].append(entry)
        made.append(entry)
        save_state_hook(state)
    return made


# Overridden by the CLI so every plant is persisted as it happens; a no-op in tests.
def save_state_hook(state: dict) -> None:  # noqa: D401
    path = state.get("_path")
    if path:
        save_state({k: v for k, v in state.items() if k != "_path"}, path)


def find(client: Any, token: str, config: str, table: str = "incident",
         sys_id: str | None = None) -> list[str]:
    """sys_ids of OPEN records whose own fields mention `token`.

    Live-verified on connector 3.6.x: `advance_search` honours exactly one plain
    `field=value` condition. Anything else (`LIKE`, `^`, STARTSWITH) is silently
    dropped and the call returns the table's default first page, so a LIKE query
    cannot find a needle. When the planter knows the record's `sys_id` it asks
    for that (`sys_id=<id>`); without one it falls back to the LIKE query, whose
    unrelated rows the token filter discards (so it can miss, never lie)."""
    query = f"sys_id={sys_id}" if sys_id else f"active=true^short_descriptionLIKE{token}"
    data = _run(client, "advance_search",
                {"table_name": table, "adv_query": query, "sysparm_limit": 20}, config)
    return [i for i in _records_with(data, token) if _is_open(data, i)]


def _is_open(data: Any, sys_id: str) -> bool:
    """False only when the record in `data` says it is inactive (the connector
    returns closed records for a `sys_id=` query)."""
    def walk(o: Any) -> bool | None:
        if isinstance(o, dict):
            if o.get("sys_id") == sys_id and "active" in o:
                return str(o["active"]).lower() != "false"
            for x in o.values():
                if isinstance(x, (dict, list)):
                    r = walk(x)
                    if r is not None:
                        return r
        elif isinstance(o, list):
            for x in o:
                r = walk(x)
                if r is not None:
                    return r
        return None
    return walk(data) is not False


def _close(client: Any, it: dict) -> None:
    """Close an incident. The resolution code is a choice list that differs per
    instance (a wrong value fails the data policy as a missing Resolution code),
    so try the known ASCII values in turn."""
    err = None
    for code in CLOSE_CODES:
        try:
            _run(client, "update_servicenow_incident",
                 {"sys_id": it["sys_id"], "state": CLOSED_STATE,
                  "work_notes": f"{TEST_LABEL}: planted test record closed by cleanup",
                  "other_fields": {"close_code": code,
                                   "close_notes": f"{TEST_LABEL} cleanup"}}, it["config"])
            return
        except PlanterError as e:
            err = e
            if "esolution code" not in str(e) and "close_code" not in str(e):
                raise
    raise err  # type: ignore[misc]


def cleanup(client: Any, state: dict) -> list[dict]:
    """Remove exactly the uncleaned items in `state`; mark each cleaned only
    after the source stops returning it."""
    done = []
    for it in state.get("items", []):
        if it.get("cleaned"):
            continue
        if it.get("generated"):
            PS.cleanup(client, load_scenario(it["scenario"]), it)
            it["cleaned"] = True
            done.append(it)
            save_state_hook(state)
            continue
        if it["table"] == SIR_TABLE:
            _run(client, "delete_SIR", {"sir_sys_id": it["sys_id"], "table_name": it["table"]},
                 it["config"])
        else:
            _close(client, it)
        if find(client, it["token"], it["config"], it["table"], it["sys_id"]):
            raise PlanterError(f"{it['label']}: still found after cleanup; left in the state file")
        it["cleaned"] = True
        done.append(it)
        save_state_hook(state)
    return done


# ------------------------------------------------------------- haystack ---
def resolve_scenarios(name_or_path: str) -> list[dict]:
    """A scenario name, or a set file (`{"scenarios": [...]}`), as loaded scenarios."""
    p = Path(name_or_path)
    if not p.exists():
        p = SCENARIO_DIR / f"{name_or_path}.json"
    if p.exists() and "scenarios" in json.loads(p.read_text()):
        return [load_scenario(n) for n in json.loads(p.read_text())["scenarios"]]
    return [load_scenario(name_or_path)]


def parse_configs(values: list[str] | None) -> dict[str, str]:
    """`--config NAME` is the ServiceNow config; `--config fortisiem=NAME` names a source's."""
    out: dict[str, str] = {}
    for v in values or []:
        src, _, name = v.partition("=")
        if name:
            out[src] = name
        else:
            out[CONNECTOR] = v
    return out


def plant_haystack(client: Any, scenarios: list[dict], configs: dict[str, str], state: dict, *,
                   env: dict | None = None, runner: Any = subprocess.run, sleep: Any = None,
                   used_path: Any = PS.USED_DESTINATIONS) -> list[dict]:
    """Plant every scenario whose source has a config (and, for a generated
    source, a generator command). A source that cannot be planted is SKIPPED
    and recorded in `state["skipped"]` with the reason: a skip is never a pass.
    Generated sources are waited on until the connector can read each item back."""
    env = os.environ if env is None else env
    made: list[dict] = []
    state.setdefault("skipped", [])
    for sc in scenarios:
        src = sc["source"]
        if tokens_for(state, sc["name"]):
            raise PlanterError(f"{sc['name']} is already planted; cleanup first")
        cfg = configs.get(src)
        if not cfg:
            state["skipped"].append({"source": src, "why": f"no config named for {src}"})
            continue
        if not PS.is_generated(sc):
            made += plant(client, sc, cfg, state)
            continue
        try:
            entries = PS.plant(client, sc, cfg, state, env=env, token_fn=new_token,
                               runner=runner, save=save_state_hook, used_path=used_path)
        except PS.GeneratorUnavailable as e:
            state["skipped"].append({"source": src, "why": str(e)})
            continue
        kw = {"sleep": sleep} if sleep else {}
        PS.wait_for_all(client, sc, entries, **kw)
        save_state_hook(state)
        made += entries
    return made


def haystack_noise(client: Any, scenarios: list[dict], configs: dict[str, str], state: dict) -> dict[str, int]:
    """{source: background items} counted from each planted source's connector."""
    out: dict[str, int] = {}
    for sc in scenarios:
        planted = sum(1 for i in state.get("items", []) if i["scenario"] == sc["name"])
        if planted and PS.is_generated(sc) and configs.get(sc["source"]):
            out[sc["source"]] = PS.noise_count(client, sc, configs[sc["source"]], planted)
    return out


# ------------------------------------------------------------ mock ServiceNow ---
MOCK_DIR = "mock_snow"          # under the box user's home
MOCK_FILES = ("mock_servicenow.py", "mock_servicenow_incident.json")
MOCK_ENV = _REPO / "scratch" / "mock_snow.env"


def mock_up_script(port: int, user: str, password: str) -> str:
    """The remote shell that (re)starts the mock on the box, loopback only, TLS
    with a throwaway self-signed cert (the connector only builds https URLs)."""
    return (f"set -e; cd ~/{MOCK_DIR}; "
            f"[ -f mock_snow.pid ] && kill $(cat mock_snow.pid) 2>/dev/null || true; "
            f"[ -f mock_snow.crt ] || openssl req -x509 -newkey rsa:2048 -nodes -keyout mock_snow.key "
            f"-out mock_snow.crt -days 30 -subj /CN=localhost >/dev/null 2>&1; "
            f"MOCK_SNOW_PASSWORD='{password}' nohup python3 mock_servicenow.py --host 127.0.0.1 --port {port} "
            f"--tls --user '{user}' >mock_snow.log 2>&1 & echo $! > mock_snow.pid; sleep 1; "
            f"kill -0 $(cat mock_snow.pid)")


def mock_down_script() -> str:
    return f"cd ~/{MOCK_DIR} 2>/dev/null && [ -f mock_snow.pid ] && kill $(cat mock_snow.pid); rm -rf ~/{MOCK_DIR}; true"


def mock_env_text(port: int, user: str, password: str) -> str:
    """The env that points `make configure WHAT=servicenow` at the mock (the
    connector runs ON the box, so the loopback URL is the box's own)."""
    return (f"SNOW_URL=https://127.0.0.1:{port}\nSNOW_API_USER={user}\nSNOW_API_PASS={password}\n"
            f"SNOW_VERIFY_SSL=false\nSNOW_AUTH_TYPE=Basic Authentication\n")


MOCK_CONFIG = "mock-snow"


def refresh_mock_config(client: Any, port: int, user: str, password: str) -> bool:
    """Upsert the `mock-snow` ServiceNow config with THIS start's credentials, then
    health-check it. Every mock-up mints a new password, so a config made earlier
    goes stale ("User Not Authenticated" at the next plant); doing it here keeps
    the config and the running mock in step. Not made the default: release-scores
    flips the default for its own run."""
    cfg = {"server_url": f"https://127.0.0.1:{port}", "username": user, "password": password,
           "verify_ssl": False, "authentication_type": "Basic Authentication"}
    client.connectors.upsert_configuration(CONNECTOR, cfg, name=MOCK_CONFIG, default=False)
    hc = client.connectors.healthcheck(CONNECTOR, config=MOCK_CONFIG)
    status = getattr(hc, "status", None)
    print(f">> config {MOCK_CONFIG}: healthcheck {status!r}")
    return str(status).lower() in ("available", "connected", "true")


def mock_box(verb: str, *, port: int = 18443, ssh: str | None = None, runner: Any = subprocess.run,
             role: str | None = None, client: Any = None) -> int:
    """mock-up / mock-down on the box named by $BOX_SSH (an EXPERIMENTAL box
    only: a stable box takes code through `make stable`, never from here)."""
    ssh = ssh or os.environ.get("BOX_SSH", "")
    if not ssh:
        raise PlanterError("mock needs BOX=<alias> with an ssh profile")
    if role is not None and role != "experimental":
        raise PlanterError(f"refusing: this box's role is {role!r}; the mock goes on an experimental box only")
    if verb == "mock-down":
        return runner(["ssh", ssh, mock_down_script()]).returncode
    user, password = "mock-user", secrets.token_urlsafe(12)
    here = _HERE
    if runner(["ssh", ssh, f"mkdir -p ~/{MOCK_DIR}"]).returncode:
        return 1
    if runner(["scp", "-q", *[str(here / f) for f in MOCK_FILES], f"{ssh}:{MOCK_DIR}/"]).returncode:
        return 1
    if runner(["ssh", ssh, mock_up_script(port, user, password)]).returncode:
        print("the mock did not start; see ~/mock_snow/mock_snow.log on the box")
        return 1
    MOCK_ENV.parent.mkdir(parents=True, exist_ok=True)
    MOCK_ENV.write_text(mock_env_text(port, user, password))
    if client is not None and not refresh_mock_config(client, port, user, password):
        print(f"the mock is up but config {MOCK_CONFIG} is not Available; see ~/{MOCK_DIR}/mock_snow.log on the box")
        return 1
    print(f"mock ServiceNow up on the box (loopback, TLS); config {MOCK_CONFIG} refreshed. "
          f"Values for another config: {MOCK_ENV.relative_to(_REPO)}")
    return 0


# --------------------------------------------------------------------- CLI ---
def _client():
    # No conftest import: it scrubs FSR_* from the environment.
    import urllib3
    from pyfsr.config import EnvConfig
    urllib3.disable_warnings()
    return EnvConfig.from_env().client(timeout=120)


def main(argv: list[str] | None = None, client: Any = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("verb", choices=["health", "plant", "find", "cleanup", "noise", "mock-up", "mock-down"])
    ap.add_argument("--scenario", default="snow_incident_needle",
                    help="a scenario, or a set such as `haystack` (every source)")
    ap.add_argument("--config", action="append",
                    help="ServiceNow config name, or SOURCE=NAME for another source; repeat "
                         "(required for plant; find/cleanup default to the state file's)")
    ap.add_argument("--token")
    ap.add_argument("--port", type=int, default=18443, help="mock-up: the mock's loopback port on the box")
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    a = ap.parse_args(argv)
    if a.verb in ("mock-up", "mock-down"):
        role = None
        if os.environ.get("BOX"):
            role = subprocess.run(["bash", str(_REPO / "scripts" / "box.sh"), "--role", os.environ["BOX"]],
                                  capture_output=True, text=True).stdout.strip() or None
        try:
            return mock_box(a.verb, port=a.port, role=role,
                            client=_client() if a.verb == "mock-up" else None)
        except PlanterError as e:
            raise SystemExit(str(e))
    client = client or _client()

    if a.verb == "health":
        for r in health(client):
            print(f"{r['config']:<24} default={r['default']!s:<5} {r['status']:<14} {r['message']}")
        return 0

    state = load_state(a.state)
    state["_path"] = a.state
    configs = parse_configs(a.config)
    snow_cfg = configs.get(CONNECTOR)
    if a.verb == "noise":
        counts = haystack_noise(client, resolve_scenarios(a.scenario), configs or {
            i["source"]: i["config"] for i in state["items"]}, state)
        print(json.dumps(counts, sort_keys=True))
        return 0
    if a.verb == "plant":
        if not configs:
            raise SystemExit("plant needs --config <ServiceNow config name> (check `health` first)")
        try:
            made = plant_haystack(client, resolve_scenarios(a.scenario), configs, state)
        except (PlanterError, PS.SourceError) as e:
            save_state_hook(state)
            raise SystemExit(f"plant stopped: {e}; cleanup will remove what was planted")
        for e in made:
            ref = e["sys_id"][-4:] if e.get("sys_id") else ",".join(i[-4:] for i in e.get("ids", []))
            print(f"planted {e['label']:<22} {e['source']:<10} token={e['token']} id=...{ref}")
        for sk in state.get("skipped", []):
            print(f"SKIPPED {sk['source']}: {sk['why']}")
        save_state_hook(state)
        return 0
    if a.verb == "find":
        known = {i["token"]: i for i in state["items"] if not i.get("generated")}
        targets = ([(a.token, snow_cfg or known.get(a.token, {}).get("config", ""),
                     known.get(a.token, {}).get("table", "incident"),
                     known.get(a.token, {}).get("sys_id"))] if a.token else
                   [(i["token"], i["config"], i["table"], i["sys_id"]) for i in state["items"]
                    if not i.get("cleaned") and not i.get("generated")])
        if not targets:
            print("nothing planted")
            return 0
        total = 0
        for tok, cfg, table, sid in targets:
            ids = find(client, tok, cfg or snow_cfg, table, sid)
            total += len(ids)
            print(f"{tok}: {[i[-4:] for i in ids]}")
        return 0 if total else 1
    done = cleanup(client, state)
    print(f"cleaned {len(done)} item(s); find returns nothing for each")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
