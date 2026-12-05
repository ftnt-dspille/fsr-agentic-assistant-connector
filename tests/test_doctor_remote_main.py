"""doctor compares box versions with each repo's REMOTE main, not the working tree of a checkout that may sit on a
stale branch, and reports that checkout's branch on its own line."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
_spec = importlib.util.spec_from_file_location("doctor_mod_rm", ROOT / "scripts" / "doctor.py")
doctor = importlib.util.module_from_spec(_spec)
sys.modules["doctor_mod_rm"] = doctor
_spec.loader.exec_module(doctor)

ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
       "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def git(d, *a):
    return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True, env=ENV).stdout.strip()


def make_checkout(tmp_path, name, rel, main_version, stale_version, behind=True):
    """A clone whose origin/main has `main_version` and whose checked-out branch `release-form` has `stale_version`."""
    bare = tmp_path / f"{name}.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True, env=ENV)
    seed = tmp_path / f"{name}-seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / rel).parent.mkdir(parents=True, exist_ok=True)
    (seed / rel).write_text(json.dumps({"version": stale_version}))
    git(seed, "add", "-A"); git(seed, "commit", "-qm", "old"); git(seed, "remote", "add", "origin", str(bare))
    git(seed, "push", "-q", "origin", "main")
    wc = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(bare), str(wc)], check=True, env=ENV)
    git(wc, "checkout", "-q", "-b", "release-form")
    if behind:   # main moves on after the checkout branched
        (seed / rel).write_text(json.dumps({"version": main_version}))
        git(seed, "commit", "-qam", "new"); git(seed, "push", "-q", "origin", "main"); git(wc, "fetch", "-q", "origin")
    return wc


class Client:
    def __init__(self, versions):
        self.versions = versions

    def get(self, path, params=None):
        return {"hydra:member": [{"name": n, "version": v} for n, v in self.versions.items()]}


def test_widget_main_version_reads_remote_main_not_the_working_tree(tmp_path):
    wc = make_checkout(tmp_path, "aa", "widget/info.json", "1.5.0", "1.4.6")
    assert json.loads((wc / "widget" / "info.json").read_text())["version"] == "1.4.6"   # the stale checkout
    v, where = doctor._widget_main_version(wc)
    assert v == "1.5.0" and where == "origin/main"


def test_box_matching_main_passes_even_when_the_checkout_is_on_a_stale_branch(tmp_path, monkeypatch):
    for n, ver in (("agenticAssistant", "1.5.0"), ("agenticAssistantMonitor", "0.9.0")):
        make_checkout(tmp_path / "widgets-src", n, "widget/info.json", ver, "0.0.1")
    monkeypatch.setattr(doctor, "WIDGETS", tmp_path)
    out = doctor._widget_on_box(Client({"agenticAssistant": "1.5.0", "agenticAssistantMonitor": "0.9.0"}))
    assert [c.status for c in out] == ["PASS", "PASS"], [c.detail for c in out]
    assert "ahead" not in " ".join(c.detail for c in out)


def test_box_behind_main_still_warns_and_names_the_dev_ship_fix(tmp_path, monkeypatch):
    make_checkout(tmp_path / "widgets-src", "agenticAssistant", "widget/info.json", "1.5.0", "1.4.6")
    make_checkout(tmp_path / "widgets-src", "agenticAssistantMonitor", "widget/info.json", "0.9.0", "0.8.0")
    monkeypatch.setattr(doctor, "WIDGETS", tmp_path)
    out = doctor._widget_on_box(Client({"agenticAssistant": "1.4.9", "agenticAssistantMonitor": "0.9.0"}))
    assert out[0].status == "WARN" and "dev-ship" in out[0].fix


def test_connector_main_version_reads_remote_main(tmp_path, monkeypatch):
    wc = make_checkout(tmp_path, "conn", "connector-fsr-agentic-assistant/info.json", "0.7.2", "0.6.0")
    monkeypatch.setattr(doctor, "ROOT", wc)
    assert doctor._connector_main_version() == "0.7.2"


def test_stale_checkout_branch_is_reported_on_its_own_line(tmp_path, monkeypatch):
    make_checkout(tmp_path / "widgets-src", "agenticAssistant", "widget/info.json", "1.5.0", "1.4.6")
    monkeypatch.setattr(doctor, "WIDGETS", tmp_path)
    monkeypatch.setattr(doctor, "ROOT", tmp_path / "nonexistent")
    monkeypatch.setattr(doctor, "FRAMEWORK", tmp_path / "nonexistent2")
    rows = {c.name: c for c in doctor.check_checkouts_vs_main()}
    c = rows["checkout:agenticAssistant"]
    assert c.status == "WARN" and "release-form" in c.detail and "1 commit(s) behind origin/main" in c.detail


def test_a_checkout_level_with_main_is_not_a_warning(tmp_path, monkeypatch):
    wc = make_checkout(tmp_path / "widgets-src", "agenticAssistant", "widget/info.json", "1.5.0", "1.4.6", behind=False)
    git(wc, "checkout", "-q", "main")
    monkeypatch.setattr(doctor, "WIDGETS", tmp_path)
    monkeypatch.setattr(doctor, "ROOT", tmp_path / "nonexistent")
    monkeypatch.setattr(doctor, "FRAMEWORK", tmp_path / "nonexistent2")
    rows = {c.name: c for c in doctor.check_checkouts_vs_main()}
    assert rows["checkout:agenticAssistant"].status == "PASS"
