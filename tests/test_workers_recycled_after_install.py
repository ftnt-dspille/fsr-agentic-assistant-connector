"""An install must leave EVERY integrations worker on the new code, or fail loudly.

Live: after `make stable`, live sanity's `workers` check failed (six workers "not on the pinned
framework") while all six ran ONE bundled build. Two defects:
  * the bundled-framework rule only knew <base>.post1.devN+g<sha>; a wheel built with framework main
    exactly ON a release tag is a bare <base>, and was read as the wrong framework;
  * nothing recycled stale workers: the check only reported them, and `make stable` never ran it.
No box: fake clients, a throwaway framework repo.
"""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import doctor  # noqa: E402
import runner_orphans as ro  # noqa: E402
import stable_install as si  # noqa: E402
import verify_workers as vw  # noqa: E402

GIT = ["-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def _git(repo, *a):
    return subprocess.run(["git", *GIT, "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def fw_repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "a")
    _git(tmp_path, "tag", "v0.14.1")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "b")
    _git(tmp_path, "tag", "v0.14.4")
    _git(tmp_path, "checkout", "-q", "-b", "other")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "side")
    _git(tmp_path, "tag", "v0.14.9")  # a tag that is NOT on main
    return tmp_path


def test_a_wheel_built_exactly_on_a_release_tag_is_the_bundled_framework(fw_repo):
    assert doctor._bundled_framework("0.14.4", "0.14.1", fw_repo) is not None
    assert doctor._framework_on_box("0.14.4", "0.14.1", "index", None, False, repo=fw_repo).status == "PASS"


def test_a_bare_version_older_than_the_pin_or_off_main_or_unknown_still_fails(fw_repo):
    assert doctor._bundled_framework("0.14.0", "0.14.1", fw_repo) is None
    assert doctor._bundled_framework("0.14.9", "0.14.1", fw_repo) is None   # tag exists, not on main
    assert doctor._bundled_framework("0.15.0", "0.14.1", fw_repo) is None   # no such tag


def worker(pid, ver="0.6.40", fw="0.14.1", build="b1"):
    return {"ok": True, "pid": pid, "connector_version": ver, "fsr_playbooks_version": fw, "build_id": build,
            "package": "p", "reference_db_present": True}


class FakeFSR:
    """Each probe round serves the next worker set, round-robin; recycle() swaps to the fixed set."""
    def __init__(self, before, after):
        self.sets, self.i, self.version, self.base, self.client = [before, after], 0, "0.6.40", "box", None
        self.recycled = 0
        self.n = 0

    def execute(self, op, params=None, timeout=30):
        ws = self.sets[min(self.recycled, 1)]
        self.n += 1
        return NS(error=None, status=200, data=ws[self.n % len(ws)])


def run(fsr, recycle, monkeypatch):
    monkeypatch.setattr(vw, "_pinned_framework", lambda: "0.14.1")
    monkeypatch.setattr(vw, "_framework_ok", lambda fw, pin: fw in (None, "unknown", pin))

    def recycler(f):
        f.recycled += 1
    return vw.verify_and_recycle("0.6.40", max_calls=30, settle=6, verbose=False, fsr=fsr,
                                 recycle=recycle, _recycler=recycler)


def test_a_stale_worker_is_recycled_and_the_recheck_passes(monkeypatch):
    stale = [worker(1), worker(2, ver="0.6.39", fw="0.14.0", build="old")]
    fsr = FakeFSR(stale, [worker(1), worker(2)])
    assert run(fsr, True, monkeypatch) == 0
    assert fsr.recycled == 1


def test_without_the_recycle_a_stale_worker_fails_and_nothing_is_recycled(monkeypatch):
    stale = [worker(1), worker(2, ver="0.6.39")]
    fsr = FakeFSR(stale, [worker(1), worker(2)])
    assert run(fsr, False, monkeypatch) == 1
    assert fsr.recycled == 0


def test_workers_still_stale_after_the_recycle_fail_loudly(monkeypatch, capsys):
    stale = [worker(1), worker(2, ver="0.6.39")]
    fsr = FakeFSR(stale, stale)
    assert run(fsr, True, monkeypatch) == 1
    assert "still not on the target after a recycle" in capsys.readouterr().out


def test_stable_install_runs_the_workers_gate_after_the_import(monkeypatch):
    seen = {}

    def fake(target, **kw):
        seen.update(target=target, recycle=kw["recycle"], fsr=kw["fsr"])
        return 0
    monkeypatch.setattr(vw, "verify_and_recycle", fake)
    client = NS()
    si.ensure_workers(client, "conn", "0.6.40", None)
    assert seen["target"] == "0.6.40" and seen["recycle"] is True and seen["fsr"].client is client


def test_stable_install_fails_loudly_when_workers_stay_stale(monkeypatch):
    monkeypatch.setattr(vw, "verify_and_recycle", lambda *a, **k: 1)
    with pytest.raises(SystemExit, match="not every worker is on"):
        si.ensure_workers(NS(), "conn", "0.6.40", None)


def test_main_calls_ensure_workers_after_installed_state():
    src = (ROOT / "scripts" / "stable_install.py").read_text()
    assert src.index("installed = installed_state(") < src.index("    ensure_workers(client, cname0") < src.index('"status": "installed"')


def test_runners_an_install_dropped_are_rebuilt_from_the_stored_definition():
    rows = [{"name": "agent-hunt:EDR sweep", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/gone"}},
            {"name": "agent-sched:Daily review", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/gone2"}},
            {"name": "agent-sched:paused", "enabled": False, "kwargs": {"wf_iri": "/api/3/workflows/gone3"}},
            {"name": "agent-hunt:alive", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/ok"}},
            {"name": "Ingestion_x", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/gone4"}}]
    ran = []

    def run_op(op, params):
        ran.append((op, params["name"]))
        return {"ok": params["name"] != "Daily review"}
    got = si.repush_runners(rows, lambda iri: iri.endswith(("ok",)), run_op)
    assert ran == [("save_hunt", "EDR sweep"), ("update_scheduled_task", "Daily review")]
    assert got["restored"] == ["agent-hunt:EDR sweep"] and got["unresolved"][0][0] == "agent-sched:Daily review"


def test_main_makes_sure_runners_exist_after_the_workers_and_before_recording_installed():
    src = (ROOT / "scripts" / "stable_install.py").read_text()
    assert src.index("    ensure_workers(client, cname0") < src.index("    ensure_runners(client, cname0)") < src.index('"status": "installed"')


class _Box:
    def __init__(self, have):
        self.have, self.calls = have, []
        self.connectors = self

    def post(self, url, q):
        return {"hydra:member": [{"uuid": "wf1"}] if self.have else []}

    def get(self, url):
        return {"isActive": True, "steps": [{"name": "auto_triage", "arguments": {
            "operation": "auto_triage", "config": "cfg-haiku",
            "params": {"severities": ["High", "Critical"], "sources": [], "notify_target": "ops"}}}]}

    def execute(self, connector, op, params=None):
        self.calls.append((op, params))
        return NS(ok=True, data={"ok": True})


def test_auto_triage_settings_are_read_before_and_rebuilt_when_the_install_dropped_it():
    saved = si.read_auto_triage(_Box(True))
    assert saved == {"module": "alerts", "agent_config": "cfg-haiku", "enabled": True,
                     "severities": ["High", "Critical"], "sources": [], "notify_target": "ops"}
    gone = _Box(False)
    assert si.restore_auto_triage(gone, "conn", saved) == "restored"
    assert gone.calls == [("set_auto_triage", saved)]
    assert si.restore_auto_triage(_Box(True), "conn", saved) == "present"
    assert si.restore_auto_triage(gone, "conn", None) == "none to restore"


def test_main_reads_auto_triage_before_the_import_and_restores_it_after_the_runners():
    src = (ROOT / "scripts" / "stable_install.py").read_text()
    assert src.index("auto_triage_before = read_auto_triage(client)") < src.index("run_import(client, zip_path, install_connector")
    assert src.index("    ensure_runners(client, cname0)") < src.index("restore_auto_triage(client, cname0, auto_triage_before)")


def test_doctor_names_a_box_with_no_auto_triage_trigger():
    class C:
        def __init__(self, rows):
            self.rows = rows

        def post(self, url, q):
            return {"hydra:member": self.rows}
    assert doctor._auto_triage_trigger(C([])).status == "WARN"
    assert doctor._auto_triage_trigger(C([{"isActive": False}])).status == "WARN"
    assert doctor._auto_triage_trigger(C([{"isActive": True}])).status == "PASS"


def test_an_orphan_row_is_reported_but_does_not_fail_the_install(monkeypatch):
    monkeypatch.setattr(si.time, "sleep", lambda s: None)
    rows = [{"name": "agent-sched:Daily review", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/gone"}}]

    class C:
        connectors = NS(execute=lambda *a, **k: NS(ok=True, data={"ok": False, "error": {"code": "not_found",
                                                                 "message": "no scheduled task named x"}}))

        def get(self, url, params=None):
            if url.startswith("/api/wf"):
                return {"hydra:member": rows}
            raise RuntimeError("404 Not Found")
    si.ensure_runners(C(), "conn")


def test_a_runner_that_vanishes_again_while_the_install_settles_is_rebuilt_again(monkeypatch):
    monkeypatch.setattr(si.time, "sleep", lambda s: None)
    rows = [{"name": "agent-hunt:sweep", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/h"}}]
    state = {"present": True, "pushes": 0}

    class C:
        connectors = None

        def get(self, url, params=None):
            if url.startswith("/api/wf"):
                return {"hydra:member": rows}
            if not state["present"]:
                raise RuntimeError("404 Not Found")
            return {}

    def execute(connector, op, params=None):
        state["pushes"] += 1
        state["present"] = True
        return NS(ok=True, data={"ok": True})
    c = C()
    c.connectors = NS(execute=execute)
    seen = {"n": 0}
    real_get = C.get

    def flaky(self, url, params=None):
        # present at the first look, gone at the second and third, back once rebuilt
        if not url.startswith("/api/wf"):
            seen["n"] += 1
            state["present"] = state["present"] and seen["n"] != 2
        return real_get(self, url, params)
    monkeypatch.setattr(C, "get", flaky)
    si.ensure_runners(c, "conn")
    assert state["pushes"] >= 1


class _SchedBox:
    """A box with the given scheduler rows; every playbook is present unless `gone` says otherwise."""

    def __init__(self, rows, gone=()):
        self.rows, self.gone = rows, set(gone)

    def get(self, url, params=None):
        if url.startswith("/api/wf"):
            return {"hydra:member": self.rows}
        if url in self.gone:
            raise RuntimeError("404 Not Found")
        return {}


_DISABLED_ORPHAN = {"name": "agent-sched:Daily alert review", "enabled": False,
                    "kwargs": {"wf_iri": "/api/3/workflows/gone"}}
_ENABLED_ORPHAN = {"name": "agent-hunt:EDR sweep", "enabled": True,
                   "kwargs": {"wf_iri": "/api/3/workflows/gone"}}


def test_a_disabled_orphan_row_warns_and_names_the_row_with_a_delete_hint():
    chk = doctor._scheduled_runners(_SchedBox([_DISABLED_ORPHAN], gone=["/api/3/workflows/gone"]))
    assert chk.status == "WARN"
    assert "agent-sched:Daily alert review" in chk.detail
    assert "delete" in chk.fix.lower()


def test_an_enabled_orphan_row_still_fails():
    chk = doctor._scheduled_runners(_SchedBox([_ENABLED_ORPHAN], gone=["/api/3/workflows/gone"]))
    assert chk.status == "FAIL"


def test_a_box_whose_runners_all_exist_passes_the_scheduled_runners_check():
    assert doctor._scheduled_runners(_SchedBox([_DISABLED_ORPHAN, _ENABLED_ORPHAN])).status == "PASS"


def test_a_scheduler_row_whose_runner_playbook_is_gone_is_flagged_with_its_enabled_state():
    rows = [{"name": "agent-hunt:a", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/x"}},
            {"name": "agent-sched:b", "enabled": False, "kwargs": {"wf_iri": "/api/3/workflows/y"}},
            {"name": "other", "enabled": True, "kwargs": {"wf_iri": "/api/3/workflows/z"}}]
    gaps = ro.runner_gaps(rows, lambda iri: iri.endswith("y"))
    assert [(g.name, g.enabled) for g in gaps] == [("agent-hunt:a", True)]
    assert ro.runner_gaps(rows, lambda iri: True) == []


def test_doctor_and_stable_install_share_one_orphan_helper():
    assert doctor.runner_gaps is ro.runner_gaps and si.runner_gaps is ro.runner_gaps
    assert doctor.scheduler_rows is ro.scheduler_rows and si.scheduler_rows is ro.scheduler_rows


def test_the_install_reports_a_disabled_orphan_row_as_an_orphan_without_failing(monkeypatch, capsys):
    monkeypatch.setattr(si.time, "sleep", lambda s: None)
    si.ensure_runners(_SchedBox([_DISABLED_ORPHAN], gone=["/api/3/workflows/gone"]), "conn")
    assert "orphan    : agent-sched:Daily alert review" in capsys.readouterr().out
