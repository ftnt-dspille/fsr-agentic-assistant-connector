"""Planted needles in sources the connector cannot write to (FortiSIEM, FortiEDR).

A SIEM incident or an EDR event is raised by a GENERATOR that runs next to the
collector or the endpoint agent, not by a connector call. This module wraps
that generator so a scenario file names the events to raise, and reads the
result back THROUGH THE CONNECTOR the agent itself uses, so a plant that the
agent's own tools cannot see fails the plant, not the model.

Nothing here knows a host, address or credential. The generator is an
operator-supplied command from the environment (a gitignored `.env*`), named by
the scenario's `generator.env`, with `{token} {host} {event} {count}`
placeholders filled per item. It is split with shlex and run without a shell.

Scenario shape (see scripts/planted/siem_incident_needle.json):

    "source": "fortisiem", "connector": "<connector name>",
    "generator": {"env": "PLANTER_SIEM_CMD"},   # or {"via": "connector", "connector", "config", "operation", "params"}
    "readback": {"operation": ..., "params": {... "{host}" "{since}" "{now}" ...},
                 "wait_secs": 600, "poll_secs": 30,
                 "status_field": "incidentStatus", "closed": ["Cleared"]},
    "cleanup":  {"operation": ..., "params": {... "{id}" ...}},
    "noise":    {"operation": ..., "params": {...}},
    "items": [{"label", "role", "host", "event", "count"}]

A record matches an item when its own fields carry the item's per-run token;
the generator is told to put the token in a field the connector returns.

A generator that cannot write a token into a field the connector returns (the
EDR host-side script raises a named detection) names a per-run DESTINATION
instead: `generator.destinations` is a pool of public addresses and `port`; the
planter picks one never used before (the used list is kept in a gitignored file,
because FortiEDR aggregates events per process + rule + destination + device, so
a repeated destination only bumps `lastSeen` on the old event and no new event
appears). That destination is the item's token, the record matching it in
`destinations` is its event, and the event id is its `number`. An EDR event
cannot be deleted: with no `cleanup` operation it is left.

`precheck` skips the source (recorded, never passed) when the endpoint's agent is
not up: the collector must be listed with an accepted state.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

ID_KEYS = ("incidentId", "id", "eventId", "sys_id")


class SourceError(RuntimeError):
    pass


class GeneratorUnavailable(SourceError):
    """No generator command is configured: the source is skipped, never passed."""


def is_generated(scenario_or_entry: dict) -> bool:
    return bool(scenario_or_entry.get("generator") or scenario_or_entry.get("generated"))


EDR_TIME = "%Y-%m-%dT%H:%M:%S.000Z"   # the format the agent's EDR lookup sends


def _times(hours: float = 2.0) -> dict[str, str]:
    now = time.time()
    return {"now": time.strftime(EDR_TIME, time.gmtime(now)),
            "since": time.strftime(EDR_TIME, time.gmtime(now - hours * 3600))}


def _fill(template: Any, **vals: str) -> Any:
    if isinstance(template, str):
        out = template
        for k, v in {**_times(), **vals}.items():
            out = out.replace("{" + k + "}", str(v))
        return out
    if isinstance(template, dict):
        return {k: _fill(v, **vals) for k, v in template.items()}
    if isinstance(template, list):
        return [_fill(v, **vals) for v in template]
    return template


USED_DESTINATIONS = Path(__file__).resolve().parent.parent / "scratch" / "edr_used_destinations.json"


def _used(path) -> list[str]:
    try:
        return list(json.loads(Path(path).read_text()))
    except (OSError, ValueError):
        return []


def mark_used(path, ip: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(sorted(set(_used(p)) | {ip})))


def pick_destination(gen: dict, used_path) -> tuple[tuple[str, int], str]:
    """((ip, port), token): the first pool address never used before. The port is
    fixed (only the address was verified to make a new event); which pair was used
    is recorded on the item. A pool with nothing left is a skip, not a repeat."""
    used = set(_used(used_path))
    for ip in gen["destinations"]:
        if ip not in used:
            return (ip, int(gen.get("port", 80))), ip
    raise GeneratorUnavailable("every destination in the pool was used before (a repeated destination "
                               "makes no new EDR event); clear scratch/edr_used_destinations.json "
                               "after the lab's events are reset, or extend the pool")


def precheck(client: Any, scenario: dict, config: str) -> None:
    """Skip the source (GeneratorUnavailable) unless each item's endpoint is up:
    `precheck.operation` lists the endpoints; the one named `item.host` must be in
    `precheck.ok` (e.g. a collector `Running`). A stopped collector made a plant
    look like a read-back failure."""
    pc = scenario.get("precheck")
    if not pc:
        return
    data = _run_op(client, scenario, config, pc)
    rows = {str(r.get(pc.get("name_field", "name"))): str(r.get(pc.get("state_field", "state")))
            for r in _walk_records(data) if pc.get("name_field", "name") in r}
    for host in sorted({i.get("host", "") for i in scenario["items"]}):
        state = rows.get(host)
        if state is None:
            raise GeneratorUnavailable(f"{scenario['name']}: no endpoint named {host!r} is listed")
        if state not in pc["ok"]:
            raise GeneratorUnavailable(f"{scenario['name']}: endpoint {host!r} is {state!r}, not one of {pc['ok']}")


def _run_generator(client: Any, scenario: dict, item: dict, token: str, env: dict, runner: Callable,
                   dest: tuple[str, int] | None = None) -> None:
    """Raise the item's events. `generator.via == "connector"` runs a remote command
    through a connector configuration on the box (the ssh connector reaching the
    endpoint that carries the generator); otherwise an operator command from the
    environment is run locally."""
    g = scenario["generator"]
    if g.get("via") != "connector":
        cmd = generator_command(scenario, item, token, env)
        done = runner(cmd, capture_output=True, text=True, timeout=180)
        if getattr(done, "returncode", 1) != 0:
            raise SourceError(f"generator for {item['label']!r} exited {done.returncode}: "
                              f"{str(getattr(done, 'stderr', ''))[:200]}")
        return
    cfg = g["config"]
    if cfg not in {getattr(c, "name", None) for c in client.connectors.configurations(g["connector"])}:
        raise GeneratorUnavailable(f"{scenario['name']}: no {g['connector']} configuration named {cfg!r} on this box")
    res = client.connectors.execute(g["connector"], g["operation"], config=cfg, params=_fill(
        g.get("params", {}), token=token, host=item.get("host", ""), event=item.get("event", ""),
        count=item.get("count", 1), dst=dest[0] if dest else "", port=dest[1] if dest else ""))
    if not getattr(res, "ok", False):
        raise SourceError(f"generator for {item['label']!r} failed: "
                          f"{str(getattr(res, 'message', '') or res)[:200]}")


def generator_command(scenario: dict, item: dict, token: str, env: dict) -> list[str]:
    name = scenario["generator"]["env"]
    raw = (env.get(name) or "").strip()
    if not raw:
        raise GeneratorUnavailable(f"{scenario['name']}: ${name} is not set (the generator command)")
    return [_fill(a, token=token, host=item.get("host", ""), event=item.get("event", ""),
                  count=item.get("count", 1)) for a in shlex.split(raw)]


def _walk_records(data: Any):
    """Every dict in `data`, outermost first."""
    if isinstance(data, dict):
        yield data
        for v in data.values():
            if isinstance(v, (dict, list)):
                yield from _walk_records(v)
    elif isinstance(data, list):
        for v in data:
            yield from _walk_records(v)


def _record_id(rec: dict) -> str | None:
    for k in ID_KEYS:
        if rec.get(k) not in (None, ""):
            return str(rec[k])
    return None


def matching(data: Any, token: str, rb: dict) -> list[str]:
    """Ids of the OPEN innermost records whose own fields carry `token`. A
    record is innermost when none of its child records also carries the token,
    so a wrapper (`{"result": [...]}`) is never counted as the match."""
    found: list[str] = []
    closed = {str(c).lower() for c in rb.get("closed", [])}
    field = rb.get("status_field")
    for rec in _walk_records(data):
        rid = _record_id(rec)
        if not rid or token not in json.dumps(rec, default=str):
            continue
        children = [c for v in rec.values() if isinstance(v, (dict, list))
                    for c in _walk_records(v) if c is not rec]
        if any(_record_id(c) and token in json.dumps(c, default=str) for c in children):
            continue
        if field and str(rec.get(field, "")).lower() in closed:
            continue
        if rid not in found:
            found.append(rid)
    return found


def _run_op(client: Any, scenario: dict, config: str, spec: dict, **vals: str) -> Any:
    vals = {**_times(float(spec.get("window_hours", 2))), **vals}
    res = client.connectors.execute(scenario["connector"], spec["operation"], config=config,
                                    params=_fill(spec.get("params", {}), **vals))
    if not getattr(res, "ok", False):
        raise SourceError(f"{spec['operation']} failed: {str(getattr(res, 'message', '') or res)[:300]}")
    return res.data


def plant(client: Any, scenario: dict, config: str, state: dict, *, env: dict,
          token_fn: Callable[[], str], runner: Callable = subprocess.run,
          save: Callable[[dict], None] = lambda s: None,
          used_path: str | os.PathLike = USED_DESTINATIONS) -> list[dict]:
    """Run the generator once per item, recording each in `state` right after
    it ran so a failure halfway leaves cleanup an exact list. The ids are
    filled in by `wait_for_all`: a SIEM incident only exists after correlation."""
    made = []
    precheck(client, scenario, config)
    for item in scenario["items"]:
        token = token_fn()
        dest = None
        if scenario["generator"].get("destinations"):
            dest, token = pick_destination(scenario["generator"], used_path)
        _run_generator(client, scenario, item, token, env, runner, dest)
        entry = {"scenario": scenario["name"], "label": item["label"], "role": item["role"],
                 "token": token, "source": scenario["source"], "generated": True,
                 "host": item.get("host", ""), "config": config, "cleaned": False,
                 "ids": []}
        if dest:
            entry["destination"] = f"{dest[0]}:{dest[1]}"
            mark_used(used_path, dest[0])
        state["items"].append(entry)
        made.append(entry)
        save(state)
    return made


def find(client: Any, scenario: dict, entry: dict) -> list[str]:
    rb = scenario["readback"]
    data = _run_op(client, scenario, entry["config"], rb, host=entry["host"], token=entry["token"])
    return matching(data, entry["token"], rb)


def wait_for_all(client: Any, scenario: dict, entries: list[dict], *,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
    """Poll until every planted item is readable through the connector, or the
    correlation window ends. A needle that never appears is an error."""
    rb = scenario["readback"]
    deadline = clock() + float(rb.get("wait_secs", 600))
    pending = [e for e in entries if not e["ids"]]
    while pending:
        for e in list(pending):
            ids = find(client, scenario, e)
            if ids:
                e["ids"] = ids
                if e.get("destination"):
                    e["number"] = ids[0]          # the grader identifies the event by its id
                pending.remove(e)
        if not pending:
            return
        if clock() >= deadline:
            raise SourceError("not readable through the connector after the correlation window: "
                              + ", ".join(e["label"] for e in pending))
        sleep(float(rb.get("poll_secs", 30)))


def cleanup(client: Any, scenario: dict, entry: dict) -> None:
    """Clear what the planter raised (ids found at plant time), then require the
    read-back to show nothing open. Mark cleaned only after that."""
    cl = scenario.get("cleanup")
    if not cl:
        return          # nothing to remove (an EDR event cannot be deleted); the used destination keeps it from recurring
    if cl:
        for rid in entry["ids"]:
            _run_op(client, scenario, entry["config"], cl, id=rid, token=entry["token"])
    if find(client, scenario, entry):
        raise SourceError(f"{entry['label']}: still open after cleanup; left in the state file")


def noise_count(client: Any, scenario: dict, config: str, planted: int = 0) -> int:
    """Background items the source holds in the scenario's noise window, counted
    from the connector (largest list of records in the answer) minus what the
    planter itself raised. Zero when the scenario declares no noise query."""
    spec = scenario.get("noise")
    if not spec:
        return 0
    data = _run_op(client, scenario, config, spec)
    biggest = 0
    for rec in _walk_records({"x": data}):
        for v in rec.values():
            if isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
                biggest = max(biggest, len(v))
    return max(biggest - planted, 0)
