"""fgt_state in the connector: advertised to triage, labelled for the analyst,
named in the prompt a NOC turn reads, and plain in the persona offer text.
(The tool's own contract is tested in the framework.)
"""
from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parents[1]


def test_fgt_state_is_a_registered_triage_tool():
    from fsr_playbooks.llm.hunt_tools import HUNT_TOOLS
    from fsr_playbooks.llm.tools import REGISTRY, TOOL_TIERS
    assert "fgt_state" in HUNT_TOOLS and "fgt_state" in REGISTRY
    assert TOOL_TIERS["fgt_state"] == 1  # a read: no approval card


def test_fgt_state_has_an_analyst_label_without_the_tool_id():
    from tool_labels import tool_label
    text = tool_label("fgt_state")
    assert text and "fgt_state" not in text


def test_fgt_state_is_in_the_persona_offer_words_and_the_prompt():
    from fsr_soc_triage.persona_author import _TOOL_WORDS
    assert "tunnel" in _TOOL_WORDS["fgt_state"]
    for rel in ("system_prompt_triage.md",
                "prompt_fragments/triage/40_hunting_instincts.md"):
        assert "fgt_state(by=tunnels|interfaces)" in (HERE / rel).read_text("utf-8"), rel
