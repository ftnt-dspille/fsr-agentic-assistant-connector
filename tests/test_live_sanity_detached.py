"""The live sanity's chat check (sanity_record_lookup) uses the DETACHED submit + chat_poll path, so
no request is held open past the box gateway's limit (nginx answered 504 to the synchronous
chat_turn twice). Red without the fix: the synchronous chat_turn carried no detached flag and no
chat_poll ran. The health check is patient and reports a slow answer as WARN."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import live_integration as li  # noqa: E402
import box_patience as bp  # noqa: E402
from fsr_live import ExecResult  # noqa: E402

ALERT = "Sample Alert Name"
TRANSCRIPT = [
    {"type": "tool_use", "id": "t1", "name": "get_record", "input": {"uuid": "u1"}},
    {"type": "tool_result", "tool_use_id": "t1", "body": {"name": ALERT}},
    {"type": "text", "text": f"The alert is named {ALERT}."},
]


class FakeClient:
    def get(self, path, params=None):
        return {"hydra:member": [{"name": ALERT, "@id": "/api/3/alerts/u1"}]}


class FakeFSR:
    def __init__(self):
        self.client = FakeClient()
        self.calls = []
        self.polls = 0

    def execute(self, op, params=None, *, timeout=None):
        self.calls.append((op, dict(params or {})))
        if op == "chat_turn":
            return ExecResult(op=op, status=200, ok=True, data={"ok": True, "accepted": True,
                                                                "stop_reason": "accepted"},
                              raw={}, elapsed=0.1)
        if op == "chat_poll":
            self.polls += 1
            return ExecResult(op=op, status=200, ok=True, data={
                "done": True, "turn": 1, "frames": [
                    {"type": "stream_end", "transcript": TRANSCRIPT, "stop_reason": "end_turn"}]},
                raw={}, elapsed=0.1)
        raise AssertionError(op)

    def save_golden(self, *a):
        pass


def test_sanity_record_lookup_submits_detached_and_polls_never_a_synchronous_turn():
    fsr = FakeFSR()
    res = li.chk_sanity_record_lookup(fsr)
    turns = [p for op, p in fsr.calls if op == "chat_turn"]
    assert turns and all(p.get("detached") is True for p in turns), \
        "the turn must be submitted detached: a synchronous chat_turn is what the gateway 504s"
    assert fsr.polls >= 1, "the answer must come from chat_poll"
    assert res.status == li.PASS, res.detail


def test_health_check_answering_after_a_gateway_504_is_a_warn_not_a_fail(monkeypatch):
    monkeypatch.setattr(bp, "BACKOFF_START_S", 0.0)
    monkeypatch.setattr(bp, "BACKOFF_MAX_S", 0.0)
    healthy = {"ok": True, "anthropic_reachable": True, "reference_db_present": True}
    answers = [ExecResult(op="health_check", status=504, ok=False, data={},
                          raw={}, elapsed=1, error={"code": "execute_http_504", "message": "gateway"}),
               ExecResult(op="health_check", status=200, ok=True, data=healthy, raw={}, elapsed=1)]

    class F:
        def execute(self, op, params=None, *, timeout=None):
            return answers.pop(0) if len(answers) > 1 else answers[0]

    res = li.chk_health(F())
    assert res.status == li.WARN
    assert "slow but healthy" in res.detail
