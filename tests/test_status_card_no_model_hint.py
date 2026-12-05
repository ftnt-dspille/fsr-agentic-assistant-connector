"""A connector-health status card is analyst-facing: it must not carry the
model-directed instruction the framework prepends to `suggestions` (and echoes
as `retry_hint`), nor the raw request line of the failed healthcheck.

Red without the filter in ops_cards._status_card_from_tool_result: the card's
"What to do" row read "Stop calling this connector and emit emit_card(...)".
"""
from __future__ import annotations

from connector_fsr_agentic_assistant.ops_cards import _status_card_from_tool_result

HINT = ("The connector cannot serve this call. Retrying cannot fix it. Stop calling "
        "this connector and emit emit_card(card_type='capability_gap') naming it.")


def _card(extra=None):
    content = {
        "ok": False, "code": "connector_unhealthy", "connector": "jirav2",
        "health_status": "Disconnected", "version": "1.0.2",
        "message": ("'jirav2' is configured but its healthcheck is failing. "
                    "HTTP 401 GET /rest/api/3/myself: Client must be authenticated. "
                    "Hint: Check the username."),
        "retry_hint": HINT, "suggestions": [HINT],
    }
    content.update(extra or {})
    frame = _status_card_from_tool_result(
        {"type": "tool_result", "content": content}, "run_op", 0)
    assert frame is not None
    return frame if isinstance(frame, dict) else frame.model_dump()


def _text(card) -> str:
    return " | ".join(str(card.get(k, "")) for k in ("title", "summary")) + " | " + \
        " | ".join(str(d["value"]) for d in card["details"])


def test_model_instruction_never_reaches_the_card():
    t = _text(_card())
    assert "emit_card" not in t and "Stop calling" not in t
    assert not any(d["label"] == "What to do" for d in _card()["details"])


def test_a_real_suggestion_still_shows():
    card = _card({"suggestions": [HINT, "Check the connector credentials."]})
    assert {"label": "What to do", "value": "Check the connector credentials."} in card["details"]


def test_raw_request_line_and_hint_tail_are_dropped():
    t = _text(_card())
    assert "/rest/api" not in t and "HTTP 401" not in t and "Hint:" not in t
    assert "jirav2" in t
