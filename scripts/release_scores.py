#!/usr/bin/env python
"""Record the N5 planted-needle scores for the connector version installed on a box.

Roadmap P3 and S1: "live quality before a release reaches the stable box". This
plants per-run needles in every source that has a config (ServiceNow always;
FortiSIEM and FortiEDR when `fortisiem=` / `fortiedr=` configs are given and the
generator command is in the environment: a source that cannot be planted is
SKIPPED and recorded, never passed), counts the background noise each source
holds, runs the planted live rows (`live_rows.py`, category
`planted_needle`) through the INSTALLED connector, cleans the plants up, and
appends ONE row to `docs/release_scores.jsonl`:

    version, commit, date, model, runs, sources, noise {source: background items},
    skipped, per-scenario {passed, runs, found, cited, distractors_clean,
    tool_calls, secs}

The file is tracked, so it carries no box details: no alias, host or config
names. It records the box ROLE only. Run it on the experimental box, on the
release candidate, before the release reaches the stable box:

    make release-scores BOX=<experimental alias> [CONFIG=<ServiceNow config>] [RUNS=2]

Each run is a paid model turn when the box model is a paid one: RUNS defaults
to 1. `--show` prints the table without touching a box.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

SCORES = ROOT / "docs" / "release_scores.jsonl"
CATEGORY = "planted_needle"
CONNECTOR = "connector-fsr-agentic-assistant"


# The checks that say "the planted evidence reached the analyst through a tool".
# A row declares one; `found` follows whichever it declares. (Reading only
# `planted_token` scored the host_and_incident row found=0 on every run.)
NEEDLE_CHECKS = ("planted_token", "planted_record", "host_and_incident")


def _needle_ok(run: dict) -> bool:
    checks = run.get("answer_checks") or {}
    return any(checks.get(c, {}).get("ok") for c in NEEDLE_CHECKS)


def scenario_score(row: dict) -> dict:
    """One live_rows result -> the recorded score. `found` = the planted
    evidence reached the answer through a tool result; `cited` = it was found
    and no verdict in the answer is uncited; `distractors_clean` = no
    distractor was shown."""
    runs = [r for r in row["runs"]]
    n = len(runs)

    def hits(check: str) -> int:
        return sum(1 for r in runs if (r.get("answer_checks") or {}).get(check, {}).get("ok"))

    cited = sum(1 for r in runs if _needle_ok(r)
                and (r.get("answer_checks") or {}).get("verdicts_are_cited", {}).get("ok", True))
    return {"passed": row["passed"], "runs": n,
            "found": sum(1 for r in runs if _needle_ok(r)), "cited": cited,
            "distractors_clean": hits("planted_not_shown"),
            "errors": sum(1 for r in runs if r.get("error")),
            "tool_calls": round(sum(len(r.get("tools") or []) for r in runs) / max(n, 1), 1),
            "secs": round(sum(r.get("secs") or 0 for r in runs) / max(n, 1))}


def build_record(results: list[dict], *, version: str, commit: str, model: str,
                 role: str, date: str, runs: int, dirty: bool,
                 noise: dict | None = None, sources: list[str] | None = None,
                 skipped: list[dict] | None = None) -> dict:
    """`noise` = background items each source held in the window (counted from
    the source, not claimed); `sources` = the sources the haystack planted;
    `skipped` = sources that could not be planted and why (a skip is not a pass)."""
    rec = {"version": version, "commit": commit + ("+dirty" if dirty else ""),
           "date": date, "model": model, "box_role": role, "runs": runs,
           "scenarios": {r["row"]: scenario_score(r) for r in results}}
    if noise is not None:
        rec["noise"] = dict(noise)
    if sources is not None:
        rec["sources"] = list(sources)
    if skipped:
        rec["skipped"] = [dict(x) for x in skipped]
    return rec


def append(record: dict, path: Path = SCORES) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")


def load(path: Path = SCORES) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def table(records: list[dict]) -> str:
    lines = ["version  commit        date        model                      scenarios (passed/runs)"]
    for r in records:
        sc = "  ".join(f"{k.split('_planted_')[-1]}={v['passed']}/{v['runs']}"
                       for k, v in r["scenarios"].items())
        nz = r.get("noise")
        tail = ("  noise " + ",".join(f"{k}={v}" for k, v in sorted(nz.items()))) if nz else ""
        lines.append(f"{r['version']:<8} {r['commit']:<13} {r['date']}  {r['model']:<26} {sc}{tail}")
    return "\n".join(lines)


def _git(*a: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True).stdout.strip()


def _box_facts() -> tuple[str, str]:
    """(connector version, model) of the INSTALLED connector, read from the box."""
    from pyfsr.config import EnvConfig
    c = EnvConfig.from_env().client(timeout=120)
    config = os.environ.get("FSR_BUILDER_CONFIG_NAME", "fsrpb-live")
    r = c.connectors.execute(CONNECTOR, "health_check", config=config, params={})
    data = getattr(r, "data", None) or (r.get("data") if isinstance(r, dict) else None) or {}
    version = str(data.get("connector_version") or "unknown")
    model = "unknown"
    for x in c.connectors.list_configurations(connector=CONNECTOR):
        row = x if isinstance(x, dict) else x.model_dump()
        if row.get("name") == config:
            conf = row.get("config") or {}
            prov = conf.get("llm_provider") or "anthropic"
            model = f"{prov}/" + str((conf.get("openai_model") if prov == "openai" else conf.get("model")) or "?")
    return version, model


def _client():
    from pyfsr.config import EnvConfig
    return EnvConfig.from_env().client(timeout=120)


@contextlib.contextmanager
def default_config(client, connector: str, name: str | None):
    """Make `name` the connector's DEFAULT configuration for the run, then put the
    previous default back (also when the run raises).

    The agent's `run_op` leaves `config` empty and so uses the connector's default.
    A planted needle lives in the configuration the planter wrote to, so with any
    other default (a stale, disconnected one) the agent reads a different source,
    gets `connector_unhealthy`, and every row fails 0/N for a reason that is the
    gate's, not the product's."""
    if not name:
        yield
        return
    cfgs = list(client.connectors.configurations(connector))
    previous = next((c.name for c in cfgs if getattr(c, "default", False)), None)
    if previous == name:
        yield
        return
    client.connectors.set_default_configuration(connector, name=name)
    try:
        yield
    finally:
        if previous:
            client.connectors.set_default_configuration(connector, name=previous)


def _planted_defaults(scenario: str, config_args: list[str], sources: list[str]) -> list[tuple[str, str]]:
    """(connector, config name) for every planted source: the configuration each
    needle was written to must be the one the agent's run_op falls back to."""
    from scripts import planter
    configs = planter.parse_configs(config_args)
    return [(sc["connector"], configs[sc["source"]]) for sc in planter.resolve_scenarios(scenario)
            if sc["source"] in sources and configs.get(sc["source"])]


def _py(*a: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, FSRPB_DEV="1")
    return subprocess.run([sys.executable, *a], env=env, cwd=ROOT, text=True)


def _noise(scenario: str, cfg_args: list[str], state: Path) -> dict:
    """Background items per generated source, counted by the planter from the
    source's own connector; {} when the planter cannot count (never a guess)."""
    done = subprocess.run([sys.executable, "scripts/planter.py", "noise", "--scenario", scenario,
                           *cfg_args, "--state", str(state)], capture_output=True, text=True,
                          cwd=ROOT, env=dict(os.environ, FSRPB_DEV="1"))
    try:
        return json.loads(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 else {}
    except (ValueError, IndexError):
        return {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", action="append",
                    help="ServiceNow config name to plant into, or SOURCE=NAME (fortisiem=..., fortiedr=...); repeat")
    ap.add_argument("--scenario", default="haystack",
                    help="a planter scenario or set; `haystack` plants every source that has a config")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--role", default="experimental", help="box role, recorded (no alias)")
    ap.add_argument("--show", action="store_true", help="print recorded scores and exit")
    ap.add_argument("--no-record", action="store_true", help="run and print, do not append")
    a = ap.parse_args()
    if a.show:
        print(table(load()))
        return 0
    if not a.config:
        raise SystemExit("--config <ServiceNow config name> is required (make plant VERB=health lists them)")

    version, model = _box_facts()
    tmp = Path(tempfile.mkdtemp(prefix="relscores_"))
    state, out = tmp / "planted_state.json", tmp / "rows.json"
    cfg_args = [x for c in a.config for x in ("--config", c)]
    plant = _py("scripts/planter.py", "plant", "--scenario", a.scenario, *cfg_args, "--state", str(state))
    if plant.returncode:
        _py("scripts/planter.py", "cleanup", "--state", str(state))
        print("could not plant the needles; nothing recorded")
        return 2
    planted = json.loads(state.read_text()) if state.exists() else {"items": []}
    sources = sorted({i.get("source", "servicenow") for i in planted["items"]})
    noise = _noise(a.scenario, cfg_args, state)
    try:
        with contextlib.ExitStack() as stack:
            for connector, name in _planted_defaults(a.scenario, a.config, sources):
                stack.enter_context(default_config(_client(), connector, name))
            run = _py("scripts/live_rows.py", "--category", CATEGORY, "--runs", str(a.runs),
                      "--planted-state", str(state), "--out", str(out), "--quiet")
    finally:
        _py("scripts/planter.py", "cleanup", "--state", str(state))
    if not out.exists():
        print("live rows produced no result; nothing recorded")
        return 2
    results = json.loads(out.read_text())
    if not results:
        print("every row was skipped; nothing recorded")
        return 2
    rec = build_record(results, version=version, commit=_git("rev-parse", "--short", "HEAD"),
                       model=model, role=a.role, date=dt.date.today().isoformat(), runs=a.runs,
                       dirty=bool(_git("status", "--porcelain", "--", "connector-fsr-agentic-assistant", "scripts")),
                       noise=noise, sources=sources, skipped=planted.get("skipped"))
    print(json.dumps(rec, indent=1))
    if not a.no_record:
        append(rec)
        print(f"appended to {SCORES.relative_to(ROOT)}")
    return run.returncode if run.returncode in (0, 1) else 2


if __name__ == "__main__":
    raise SystemExit(main())
