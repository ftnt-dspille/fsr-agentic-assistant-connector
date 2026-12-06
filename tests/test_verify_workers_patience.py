"""verify_workers probes health_check through the shared patience policy: a gateway 504 or a slow
answer is retried, a probe that answers only after retries is a WARN (the gate still passes), and
a probe still transient at the deadline fails the gate. Red without the fix: the first 504 was
counted as an error and the gate FAILed with no worker seen."""
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import box_patience as bp  # noqa: E402
import verify_workers as vw  # noqa: E402

TARGET = "9.9.9"
HEALTHY = NS(status=200, error=None, data={
    "pid": 4242, "connector_version": TARGET, "build_id": None, "package": "pkg",
    "fsr_playbooks_version": None, "fsr_playbooks_install_origin": None,
    "reference_db_present": True})
GATEWAY = NS(status=504, error={"code": "execute_http_504", "message": "gateway timeout"}, data={})


class FakeFSR:
    base = "https://box.example.com"

    def __init__(self, answers):
        self.answers = list(answers)
        self.version = None
        self.calls = []

    def execute(self, op, params=None, *, timeout=None):
        self.calls.append((op, timeout))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture(autouse=True)
def _no_real_waiting(monkeypatch):
    monkeypatch.setattr(bp, "BACKOFF_START_S", 0.0)
    monkeypatch.setattr(bp, "BACKOFF_MAX_S", 0.0)
    monkeypatch.setattr(vw, "_pinned_framework", lambda: None)


def test_gateway_504_probes_are_retried_and_the_gate_passes_with_a_warn(capsys):
    fsr = FakeFSR([GATEWAY, GATEWAY, HEALTHY])
    rc = vw.verify(TARGET, max_calls=3, settle=1, verbose=False, fsr=fsr)
    out = capsys.readouterr().out
    assert rc == 0
    assert "WARN:" in out and "slow but healthy" in out
    assert "PASS:" in out
    assert all(t == bp.CALL_TIMEOUT_S for _, t in fsr.calls), "each probe runs with the policy's call timeout"


def test_a_worker_that_is_still_gateway_timed_out_at_the_deadline_fails_the_gate(monkeypatch, capsys):
    monkeypatch.setattr(bp, "DEADLINE_S", 0.0)
    fsr = FakeFSR([GATEWAY])
    rc = vw.verify(TARGET, max_calls=2, settle=1, verbose=False, fsr=fsr)
    assert rc == 1
    assert "FAIL:" in capsys.readouterr().out
