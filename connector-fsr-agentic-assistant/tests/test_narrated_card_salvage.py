"""A card the model WROTE as reply text (`emit_card(card_type=..., payload={...})`) becomes the real card, and the raw
call never reaches the analyst. Live: a NOC follow-up turn showed the whole verdict call, braces and all."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def ops():
    for name in ("connectors", "connectors.core", "connectors.core.connector"):
        sys.modules.setdefault(name, types.ModuleType(name))

    class ConnectorError(Exception):
        pass

    sys.modules["connectors.core.connector"].ConnectorError = ConnectorError
    pkg = types.ModuleType("_fsrpb_conn")
    pkg.__path__ = [str(ROOT)]
    sys.modules["_fsrpb_conn"] = pkg
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    for _k in [k for k in sys.modules if k.startswith("_fsrpb_conn.")]:
        del sys.modules[_k]
    spec = importlib.util.spec_from_file_location(
        "_fsrpb_conn.operations", ROOT / "operations.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_fsrpb_conn.operations"] = mod
    spec.loader.exec_module(mod)
    return mod



_PROSE = "Handover for Next Shift\nBranch VPN tunnel is flapping."
_CALL = '''emit_card(
card_type="verdict",
payload={
"disposition": "needs_more_info",
"severity": "high",
"confidence": 0.7,
"summary": "The tunnel keeps dropping; root cause not confirmed (link or config?).",
"findings": [{"claim": "Firewall logs show down/up cycles.", "evidence": ["call_faz_search_ip"]}],
"unknowns": ["Is the link physically unstable?"],
"recommended_actions": [],
"id": "verdict_vpn_flapping_676"
}
)'''


def _salvage(ops, transcript):
    return sys.modules["_fsrpb_conn.ops_offers"]._salvage_narrated_cards(transcript)


def test_written_call_is_cut_from_the_text(ops):
    out = _salvage(ops, [{"type": "text", "text": "Verdict Card\n\n" + _CALL + "\n\n" + _PROSE}])
    assert out is not None and out.mechanism == "connector.salvage_narrated_card"
    texts = [w["text"] for w in out if w.get("type") == "text"]
    assert texts and all("emit_card" not in t and '"disposition"' not in t for t in texts)
    assert "Handover for Next Shift" in texts[0]


def test_valid_written_call_becomes_a_card_after_its_text(ops, monkeypatch):
    import fsr_playbooks.mcp_server.tools_emit as te
    monkeypatch.setattr(te, "emit_card", lambda card_type, payload: {"ok": True, "card": {"type": card_type, **payload}})
    out = _salvage(ops, [{"type": "text", "text": _CALL + "\n\n" + _PROSE}])
    assert [w.get("type") for w in out] == ["text", "verdict"]
    assert out[1]["disposition"] == "needs_more_info"


def test_verdict_without_turn_evidence_is_cut_not_carded(ops):
    # The framework refuses a verdict that cites no evidence id from this turn (the written call invents them), so the
    # salvage never fabricates the card: the call is cut and the prose stays.
    out = _salvage(ops, [{"type": "text", "text": _CALL + "\n\n" + _PROSE}])
    assert [w.get("type") for w in out] == ["text"] and out[0]["text"].startswith("Handover")


def test_unparseable_call_is_still_cut(ops):
    broken = 'emit_card(card_type="verdict", payload={"summary": "x", oops})'
    out = _salvage(ops, [{"type": "text", "text": broken + "\nReal prose."}])
    assert [w["text"] for w in out] == ["Real prose."]


def test_braces_inside_strings_do_not_end_the_payload(ops):
    call = 'emit_card(card_type="verdict", payload={"summary": "a } brace", "disposition": "benign"})'
    out = _salvage(ops, [{"type": "text", "text": call + " after"}])
    assert [w["text"] for w in out if w.get("type") == "text"] == ["after"]


def test_text_without_a_call_is_untouched(ops):
    assert _salvage(ops, [{"type": "text", "text": "I would call emit_card for that, but no."}]) is None
