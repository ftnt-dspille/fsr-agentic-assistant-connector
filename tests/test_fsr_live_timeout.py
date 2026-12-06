"""LiveFSR.execute must honour its per-call timeout. It used to accept `timeout=` and drop it, so
a timeout=30 health probe ran on the client's own default. Red without the fix: the client never
sees the per-call value."""
import sys
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fsr_live  # noqa: E402


class _Connectors:
    def __init__(self, client):
        self.client = client

    def execute(self, connector, op, **kw):
        self.client.seen.append(self.client.timeout)
        return NS(data={"ok": True}, status="Success", message="", model_dump=lambda: {})


class _Client:
    def __init__(self, timeout):
        self.timeout = timeout
        self.seen = []
        self.connectors = _Connectors(self)


def test_per_call_timeout_is_applied_during_the_call_and_restored_after():
    client = _Client(timeout=180)
    fsr = fsr_live.LiveFSR(config="", version="0.1.0", client=client)
    fsr.execute("health_check", {}, timeout=90)
    assert client.seen == [90], "the call must run with the per-call timeout"
    assert client.timeout == 180, "the client's own timeout must be restored after the call"


def test_no_timeout_argument_leaves_the_client_timeout_alone():
    client = _Client(timeout=180)
    fsr = fsr_live.LiveFSR(config="", version="0.1.0", client=client)
    fsr.execute("health_check", {})
    assert client.seen == [180]
