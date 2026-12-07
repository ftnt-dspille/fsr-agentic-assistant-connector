"""One patience policy for every call that reaches a FortiSOAR box.

A healthy box can still answer slowly: a health_check on a loaded box took 44 s, and a
synchronous chat_turn runs past the gateway's own limit (nginx answers 504). Fixed short
timeouts then fail a box that is fine. So every box call goes through `retry_until`:

  * a transient failure (client timeout, connection drop, 502/503/504 from the gateway)
    is retried with exponential backoff until the policy DEADLINE;
  * a call that succeeds only after retries, or takes longer than `slow_warn_s`, is
    "slow but healthy": the caller reports it as a WARN, never a FAIL;
  * a call still transient at the deadline raises `BoxUnresponsive` (a real FAIL).

Non-transient answers (a 401, a 400 body, a handler error) are returned at once: retrying
them hides the defect.

The numbers live in scripts/box_policy.json, the one source (the live-sanity JS reads it too).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

POLICY_PATH = Path(__file__).with_name("box_policy.json")
POLICY: dict = json.loads(POLICY_PATH.read_text())
CALL_TIMEOUT_S: float = float(POLICY["call_timeout_s"])
DEADLINE_S: float = float(POLICY["deadline_s"])
BACKOFF_START_S: float = float(POLICY["backoff_start_s"])
BACKOFF_MAX_S: float = float(POLICY["backoff_max_s"])
SLOW_WARN_S: float = float(POLICY["slow_warn_s"])
GATEWAY_STATUSES: frozenset[int] = frozenset(int(s) for s in POLICY["gateway_statuses"])
CALL_TIMEOUT_OVERRIDES: dict[str, float] = {k: float(v) for k, v in
                                 (POLICY.get("call_timeout_overrides") or {}).items()}

_TIMEOUT_WORDS = ("timeout", "timed out", "readtimeout")


class BoxUnresponsive(RuntimeError):
    """The box did not answer usefully within the policy deadline (a real FAIL)."""

    def __init__(self, what: str, attempts: int, elapsed: float, reason: str):
        super().__init__(f"{what}: still no answer after {attempts} attempt(s) in {elapsed:.0f}s "
                         f"(deadline {DEADLINE_S:.0f}s): {reason}")
        self.what, self.attempts, self.elapsed, self.reason = what, attempts, elapsed, reason


@dataclass
class Patient:
    """A call that finally answered. `slow` = it needed retries or ran past slow_warn_s."""
    value: Any
    attempts: int
    elapsed: float

    @property
    def slow(self) -> bool:
        return self.attempts > 1 or self.elapsed >= SLOW_WARN_S

    def warn_detail(self) -> str:
        return (f"slow but healthy: answered after {self.attempts} attempt(s) in {self.elapsed:.0f}s "
                f"(a box call that needs retries is a WARN, not a failure)")


def timeout_for(operation: str) -> float:
    """The per-call timeout for one named operation: its override in box_policy.json, or the
    policy default. A long-by-design call (an audit export) names its own budget there."""
    return CALL_TIMEOUT_OVERRIDES.get(operation, CALL_TIMEOUT_S)


def transient_exception(e: BaseException) -> str | None:
    """Why an exception is a transient box failure, or None when it is a real error."""
    name = type(e).__name__
    text = f"{name}: {e}".lower()
    if any(w in text for w in _TIMEOUT_WORDS) or name in ("ConnectionError", "ConnectTimeout"):
        return f"{name}"
    # A pyfsr/FortiSOAR error carries status_code; a requests HTTPError carries it on .response.
    for status in (getattr(e, "status_code", None), getattr(getattr(e, "response", None), "status_code", None)):
        if status in GATEWAY_STATUSES:
            return f"HTTP {status} from the gateway"
    return None


def _http_status(res: Any) -> int:
    """The HTTP status of an answer, or 0. pyfsr's ExecuteResult.status is a word ("Success")."""
    s = getattr(res, "status", None)
    if isinstance(s, int):
        return s
    return int(s) if isinstance(s, str) and s.isdigit() else 0


def transient_result(res: Any) -> str | None:
    """Why an ExecResult-like answer (.status, .error) is a transient box failure, or None."""
    status = _http_status(res)
    if status in GATEWAY_STATUSES:
        return f"HTTP {status} from the gateway"
    err = getattr(res, "error", None)
    text = str(err or "").lower()
    if any(w in text for w in _TIMEOUT_WORDS) or "gateway" in text:
        return f"transient: {str(err)[:120]}"
    return None


def retry_until(fn: Callable[[], Any], *, what: str,
                transient: Callable[[Any], str | None] = transient_result,
                deadline_s: float | None = None,
                sleep: Callable[[float], None] = time.sleep,
                clock: Callable[[], float] = time.monotonic) -> Patient:
    """Call `fn` until it answers non-transiently, or raise BoxUnresponsive at the deadline.

    `fn` may raise; a transient exception is retried, any other exception propagates.
    `transient` classifies a returned value (the default reads ExecResult status/error)."""
    budget = DEADLINE_S if deadline_s is None else deadline_s
    start = clock()
    attempts = 0
    delay = BACKOFF_START_S
    while True:
        attempts += 1
        reason: str | None
        try:
            value = fn()
            reason = transient(value)
        except Exception as e:  # noqa: BLE001 -- only transient ones are retried; the rest re-raise
            reason = transient_exception(e)
            if reason is None:
                raise
            value = None
        if reason is None:
            return Patient(value=value, attempts=attempts, elapsed=clock() - start)
        elapsed = clock() - start
        if elapsed + delay > budget:
            raise BoxUnresponsive(what, attempts, elapsed, reason)
        sleep(delay)
        delay = min(delay * 2, BACKOFF_MAX_S)
