"""schedule_shift_summary: put the end-of-shift digest on a cron so an
unattended box mails the overnight SOC report by itself (S2 "A week
unattended").

Unlike a scheduled AGENT task, this fires the deterministic shift_summary op (a
report over stored data, no model turn) and lets shift_summary send the digest
through the configured channel itself. The runner playbook is therefore one
Connectors step calling shift_summary(hours, notify), not a chat_turn.

These cases pin the contract:
  - the compiled runner is one shift_summary step with notify + the hours window
    baked in (no model, no notify_finding -- shift_summary notifies itself)
  - the op compiles + pushes the runner, creates the schedule row on the cron,
    and persists a task def marked intent='shift_summary' so list/get/delete
    manage it like any scheduled task
  - a malformed cron is refused up front -- nothing is compiled or pushed
  - the op is wired into the connector's live-operation map
"""
import os
import sys
import types
import importlib.util
from pathlib import Path

import pytest

# Off-platform the tree framework reports an editable 0.0.1, not the pinned
# wheel version; FSRPB_DEV tells _import_fsr_playbooks this is dev and to import
# it anyway (same flag the laptop sidecar uses).
os.environ.setdefault("FSRPB_DEV", "1")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="module")
def operations():
    """Load operations.py as a package submodule so its relative imports resolve
    off-platform (mirrors test_scheduled_task_runs)."""
    for name in ("connectors", "connectors.core", "connectors.core.connector"):
        sys.modules.setdefault(name, types.ModuleType(name))
    if not hasattr(sys.modules["connectors.core.connector"], "ConnectorError"):
        sys.modules["connectors.core.connector"].ConnectorError = type(
            "ConnectorError", (Exception,), {})
    pkg = types.ModuleType("_fsrpb_shiftsched")
    pkg.__path__ = [str(ROOT)]
    sys.modules["_fsrpb_shiftsched"] = pkg
    for _k in [k for k in sys.modules if k.startswith("_fsrpb_shiftsched.")]:
        del sys.modules[_k]
    spec = importlib.util.spec_from_file_location(
        "_fsrpb_shiftsched.operations", ROOT / "operations.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_fsrpb_shiftsched.operations"] = mod
    spec.loader.exec_module(mod)
    importlib.import_module("_fsrpb_shiftsched.storage")
    return mod


@pytest.fixture()
def sched(operations):
    return sys.modules["_fsrpb_shiftsched.ops_scheduling"]


import storage as S  # noqa: E402


@pytest.fixture()
def store(operations, tmp_path, monkeypatch):
    st = S.Storage(tmp_path / "shift.db")
    pkg_storage = sys.modules.get("_fsrpb_shiftsched.storage") or S
    monkeypatch.setattr(pkg_storage, "_DEFAULT_STORAGE", st)
    return st


class _FakeMr:
    """A crudhub stub: the schedule list is empty, every POST/PUT is recorded."""

    def __init__(self):
        self.calls = []

    def __call__(self, path, method="GET", body=None, params=None):
        self.calls.append((path, method, body))
        if method == "GET":
            return {"hydra:member": []}
        return {"id": "sched-fernet-token"}


@pytest.fixture()
def wired(sched, monkeypatch):
    """Patch transport + push so the op runs with no box: a fake crudhub and a
    push that returns a runner playbook uuid."""
    mr = _FakeMr()
    monkeypatch.setattr(sched, "_require_transport", lambda *a, **k: (mr, None))
    monkeypatch.setattr(sched, "push_playbook", lambda config, params: {
        "ok": True, "workflow_uuid": "wf-uuid-1",
        "collection_uuid": "coll-uuid-1",
        "workflows": [{"uuid": "wf-uuid-1"}], "raw": {}})
    return mr


def test_shift_runner_is_one_shift_summary_step_with_notify(sched):
    """The compiled runner is a single Connectors step calling shift_summary
    with the hours window and notify baked in -- no model, no notify_finding."""
    out = sched._compile_shift_runner_playbook("shift-digest", 8, "fsrpb-anthropic",
                                               notify=True)
    assert out["ok"], out["errors"]
    import json
    text = json.dumps(out["workflow_json"])
    assert '"shift_summary"' in text          # the op
    assert '"notify"' in text                 # it notifies itself
    assert '"chat_turn"' not in text          # NOT an agent turn
    assert '"notify_finding"' not in text     # shift_summary notifies, not the runner


def test_schedule_creates_row_and_persists_def(sched, store, wired):
    """The op compiles + pushes the runner, POSTs the schedule on the cron, and
    stores a def marked intent='shift_summary' so list/get/delete manage it."""
    res = sched.schedule_shift_summary(
        {"config_id": "x"},
        {"cron": "0 7 * * *", "agent_config": "fsrpb-anthropic", "hours": 12})
    assert res["ok"], res
    assert res["name"] == "shift-digest"
    assert res["wf_iri"] == "/api/3/workflows/wf-uuid-1"
    assert res["schedule_name"] == "agent-sched:shift-digest"

    # the schedule row was POSTed with the cron parsed into a crontab
    posts = [c for c in wired.calls if c[1] == "POST"]
    assert posts, "no schedule POST was made"
    body = posts[-1][2]
    assert body["crontab"]["minute"] == "0" and body["crontab"]["hour"] == "7"
    assert body["kwargs"]["wf_iri"] == "/api/3/workflows/wf-uuid-1"

    # the def is persisted and discriminated as a shift digest (not an agent task)
    d = store.get_scheduled_task("shift-digest")
    assert d is not None
    assert d["intent"] == "shift_summary"
    assert d["allow_mutating"] == 0
    assert d["cron"] == "0 7 * * *"
    assert d["enabled"]


def test_bad_cron_is_refused_before_push(sched, store, wired):
    """A malformed cron fails fast: nothing is compiled, pushed or scheduled."""
    res = sched.schedule_shift_summary(
        {"config_id": "x"},
        {"cron": "not a cron", "agent_config": "fsrpb-anthropic"})
    assert not res.get("ok")
    assert res["error"]["code"] == "bad_cron"
    assert wired.calls == []                      # no transport touched
    assert store.get_scheduled_task("shift-digest") is None


def test_op_is_wired_into_the_live_map(operations):
    assert "schedule_shift_summary" in operations._LIVE_OPERATIONS
