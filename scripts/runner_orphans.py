"""The one definition of an orphan scheduler row, shared by doctor (the box check) and stable_install
(the after-install repush and its orphan report).

A scheduled hunt or agent task (a scheduler row named `agent-hunt:` or `agent-sched:`) fires a runner
playbook the connector GENERATED. When that playbook is gone the row is an orphan: it fires into
nothing. An enabled orphan is a live failure. A disabled one fires nothing, but it still names a
definition that is gone, so it is reported too, as a row to delete.
"""
from __future__ import annotations

from dataclasses import dataclass

# Each scheduler-row prefix maps to the connector op that rebuilds its runner from the stored definition.
RUNNER_REPUSH = (("agent-hunt:", "save_hunt"), ("agent-sched:", "update_scheduled_task"))
RUNNER_PREFIXES = tuple(prefix for prefix, _ in RUNNER_REPUSH)


@dataclass(frozen=True)
class RunnerGap:
    name: str          # the scheduler row, e.g. "agent-sched:Daily alert review"
    op: str            # the connector op that would rebuild its runner
    definition: str    # the stored definition's name (the row name without its prefix)
    enabled: bool


def runner_gaps(rows: list[dict], exists) -> list[RunnerGap]:
    """Every scheduler row, enabled or not, whose runner playbook is gone. `exists(iri)` says whether
    the playbook is on the box. A row with no runner iri is not judged."""
    out = []
    for r in rows:
        name = str(r.get("name") or "")
        iri = (r.get("kwargs") or {}).get("wf_iri")
        if not iri:
            continue
        for prefix, op in RUNNER_REPUSH:
            if name.startswith(prefix) and not exists(iri):
                out.append(RunnerGap(name, op, name[len(prefix):], bool(r.get("enabled", True))))
    return out


def scheduler_rows(client) -> list[dict]:
    r = client.get("/api/wf/api/scheduled/", params={"format": "json", "offset": 0, "limit": 2147483647})
    return (r or {}).get("hydra:member") or (r or {}).get("results") or []


def playbook_exists(client, iri: str) -> bool:
    try:
        client.get(iri if iri.startswith("/") else "/" + iri)
        return True
    except Exception as e:  # noqa: BLE001
        if "404" in str(e) or "not found" in str(e).lower():
            return False
        raise
