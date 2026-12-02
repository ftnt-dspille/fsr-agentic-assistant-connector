"""An action the analyst approved in chat is listed in the Monitor's
Autonomy data with its approver and its reverse, and Undo runs it.

Box-free: the real sqlite `Storage` on a temp file, the reverse op's dispatch
stubbed. Actions with no reverse come back with `undo: None` (the Monitor
then says so instead of showing a button).
"""
from __future__ import annotations

import time

import pytest

import ops_policy


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("FSR_PLAYBOOK_BUILDER_DB", str(tmp_path / "test.db"))
    from connector_fsr_agentic_assistant import storage
    storage._DEFAULT_STORAGE = None
    s = storage.default_storage()
    monkeypatch.setattr(ops_policy, "_load_autonomy_policy",
                        lambda force=False: (None, None))
    yield s
    storage._DEFAULT_STORAGE = None


def _approve_in_chat(store, card_id, connector, operation, args, *, actor="Ana Analyst",
                     ok=True, at=None):
    sid = "chat-1"
    store.save_card(sid, {"type": "action_card", "id": card_id, "connector": connector,
                          "operation": operation, "summary": f"{operation} {args}"})
    assert store.claim_card_decision(sid, card_id, "approve", actor) is None
    store.record_card_execution(sid, card_id, connector=connector, operation=operation,
                                config=None, args=args, ok=ok)
    return sid


def _ops():
    from connector_fsr_agentic_assistant import operations
    return operations


def test_a_chat_approved_block_is_listed_with_approver_and_inverse(store):
    sid = _approve_in_chat(store, "c-block", "fortigate-firewall", "block_ip",
                           {"ip": "203.0.113.7"})
    (row,) = _ops().list_shadow_decisions({}, {})["approved_actions"]
    assert (row["session_id"], row["card_id"]) == (sid, "c-block")
    assert row["actor"] == "Ana Analyst" and row["human"] == "approve"
    assert row["undo"] == {"connector": "fortigate-firewall", "op": "unblock_ip"}
    assert row["executed"] is True
    assert row["undone_at"] is None and "block_ip" in row["summary"]


def test_an_action_with_no_inverse_says_so_not_a_fake_undo(store):
    _approve_in_chat(store, "c-note", "fortisoar", "create_comment", {"x": 1})
    (row,) = _ops().list_shadow_decisions({}, {})["approved_actions"]
    assert row["undo"] is None


def test_a_failed_run_is_not_listed(store):
    _approve_in_chat(store, "c-fail", "fortigate-firewall", "block_ip",
                     {"ip": "203.0.113.8"}, ok=False)
    assert _ops().list_shadow_decisions({}, {})["approved_actions"] == []


def test_undo_from_the_list_runs_the_inverse_once_and_marks_the_row(store, monkeypatch):
    sid = _approve_in_chat(store, "c-block", "fortigate-firewall", "block_ip",
                           {"ip": "203.0.113.7"})
    calls = []
    import fsr_playbooks.llm.tools as tools
    monkeypatch.setattr(tools, "dispatch", lambda name, args, **kw: (
        calls.append((args["op"], args["params"])) or {"ok": True}))
    ops = _ops()
    res = ops.undo_action({}, {"session_id": sid, "card_id": "c-block",
                               "actor": {"name": "Bo Reviewer"}})
    assert res["ok"] is True and calls == [("unblock_ip", {"ip": "203.0.113.7"})]
    (row,) = ops.list_shadow_decisions({}, {})["approved_actions"]
    assert row["undone_by"] == "Bo Reviewer" and row["undone_at"] is not None
    again = ops.undo_action({}, {"session_id": sid, "card_id": "c-block"})
    assert again["ok"] is False and again["error"]["code"] == "already_undone"


def test_a_policy_card_is_not_listed_twice(store):
    sid = _approve_in_chat(store, "c-pol", "fortigate-firewall", "block_ip",
                           {"ip": "203.0.113.9"})
    store.save_card(sid, {"type": "action_card", "id": "c-pol",
                          "connector": "fortigate-firewall", "operation": "block_ip",
                          "policy": {"rule": "block-external-ip", "outcome": "would_act"}})
    out = _ops().list_shadow_decisions({}, {})
    assert out["approved_actions"] == []
    assert [d["card_id"] for d in out["decisions"]] == ["c-pol"]
