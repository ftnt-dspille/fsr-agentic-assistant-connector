"""One patience policy for every box call: transient failures are retried to a deadline, a healthy
but slow box is a WARN (never a FAIL), and a non-transient answer is never retried.

No box: a fake clock and a fake sleep. Each test is red on the code it guards (the fixed
timeouts and the unretried calls it replaced)."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import box_patience as bp  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


def _seq(*answers):
    """A callable that returns/raises each answer in turn, then keeps returning the last one."""
    items = list(answers)

    def fn():
        a = items.pop(0) if len(items) > 1 else items[0]
        if isinstance(a, BaseException):
            raise a
        return a
    return fn


GATEWAY = NS(status=504, error={"code": "execute_http_504", "message": "gateway timeout"}, data={})
OK = NS(status=200, error=None, data={"ok": True})


def test_gateway_504_is_retried_until_the_box_answers_and_is_slow_not_failed():
    clk = Clock()
    p = bp.retry_until(_seq(GATEWAY, GATEWAY, OK), what="health", sleep=clk.sleep, clock=clk)
    assert p.value is OK
    assert p.attempts == 3
    assert p.slow is True
    assert "slow but healthy" in p.warn_detail()


def test_a_call_that_is_still_transient_at_the_deadline_is_a_failure():
    clk = Clock()
    with pytest.raises(bp.BoxUnresponsive) as ei:
        bp.retry_until(_seq(GATEWAY), what="health", deadline_s=60, sleep=clk.sleep, clock=clk)
    assert "still no answer" in str(ei.value)
    assert ei.value.elapsed <= 60


def test_a_client_timeout_exception_is_retried_then_answers():
    clk = Clock()
    boom = type("ReadTimeout", (Exception,), {})("read timed out")
    p = bp.retry_until(_seq(boom, OK), what="health", sleep=clk.sleep, clock=clk)
    assert p.attempts == 2 and p.value is OK


def test_a_non_transient_answer_is_returned_at_once_never_retried():
    clk = Clock()
    unauthorised = NS(status=401, error={"code": "execute_http_401", "message": "bad creds"}, data={})
    p = bp.retry_until(_seq(unauthorised), what="health", sleep=clk.sleep, clock=clk)
    assert p.attempts == 1 and p.value is unauthorised
    assert p.slow is False


def test_a_non_transient_exception_propagates():
    clk = Clock()
    with pytest.raises(ValueError):
        bp.retry_until(_seq(ValueError("bad body")), what="health", sleep=clk.sleep, clock=clk)


def test_pyfsr_execute_result_status_word_is_not_parsed_as_an_http_status():
    # pyfsr's ExecuteResult.status is a word ("Success"); it must not crash the classifier.
    clk = Clock()
    success = NS(status="Success", error=None, data={})
    p = bp.retry_until(_seq(success), what="health", sleep=clk.sleep, clock=clk)
    assert p.attempts == 1 and p.slow is False


def test_policy_is_one_file_and_is_deadline_sized_for_a_loaded_box():
    raw = json.loads((ROOT / "scripts" / "box_policy.json").read_text())
    assert bp.DEADLINE_S == float(raw["deadline_s"]) >= 180, "several minutes, not seconds"
    assert bp.CALL_TIMEOUT_S >= 60, "a loaded health_check took 44 s; one call must be allowed that"
    assert bp.CALL_TIMEOUT_S < bp.DEADLINE_S
    assert {502, 503, 504} <= bp.GATEWAY_STATUSES
