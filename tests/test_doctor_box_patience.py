"""doctor's health probe is patient: a gateway timeout is retried, and a probe that answers only
after retries is reported as slow-but-healthy (a WARN), not a failed connector health. Box-free.
Red without the fix: _health was a single unretried call that returned the data alone."""
import sys
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import box_patience as bp  # noqa: E402
import doctor  # noqa: E402


class ReadTimeout(Exception):
    pass


class _Connectors:
    def __init__(self, answers):
        self.answers = list(answers)

    def execute(self, connector, op, **kw):
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a


def test_health_probe_retried_past_a_timeout_reports_slow_not_failed(monkeypatch):
    monkeypatch.setattr(bp, "BACKOFF_START_S", 0.0)
    monkeypatch.setattr(bp, "BACKOFF_MAX_S", 0.0)
    ok = NS(status="Success", data={"ok": True, "pid": 7, "connector_version": "1.0.0"})
    client = NS(connectors=_Connectors([ReadTimeout("read timed out"), ok]))
    data, patient = doctor._health(client, None)
    assert data["ok"] is True
    assert patient.slow is True
    assert "slow but healthy" in patient.warn_detail()


def test_doctor_client_uses_the_policy_call_timeout(monkeypatch):
    seen = {}

    class FakeFortiSOAR:
        def __init__(self, *a, **kw):
            seen.update(kw)

    monkeypatch.setitem(sys.modules, "pyfsr", NS(FortiSOAR=FakeFortiSOAR))
    doctor._client({"FSR_BASE_URL": "https://box.example.com", "FSR_USERNAME": "u", "FSR_PASSWORD": "p"})
    assert seen["timeout"] == bp.CALL_TIMEOUT_S
