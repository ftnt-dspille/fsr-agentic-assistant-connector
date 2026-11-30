"""The shift digest as an email: render_html + the email-only HTML wiring.

A notification to email sent the digest's plain text, and the mail client
collapsed the newlines into one unreadable blob (the smtp send_email body is
richtext). shift_summary now renders an HTML body for the email channel; Slack/
Teams keep the plain text (HTML tags would show raw there).

These pin the contract:
  - render_html carries the same sections as the text, as real HTML (no reliance
    on newlines), and ESCAPES every record-supplied string (no markup injection)
  - a priority badge is shown for a prioritized waiting case
  - empty sections render their "nothing" line, not a broken list
  - with a base URL, a case name is a link to its record; without one it is plain
  - the email channel's send_email body is the HTML (+ text/html); a non-email
    channel (Slack) keeps the plain text
"""
import sys
import types
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="module")
def mod():
    for name in ("connectors", "connectors.core", "connectors.core.connector"):
        sys.modules.setdefault(name, types.ModuleType(name))
    if not hasattr(sys.modules["connectors.core.connector"], "ConnectorError"):
        sys.modules["connectors.core.connector"].ConnectorError = type(
            "ConnectorError", (Exception,), {})
    pkg = types.ModuleType("_fsrpb_html")
    pkg.__path__ = [str(ROOT)]
    sys.modules["_fsrpb_html"] = pkg
    for _k in [k for k in sys.modules if k.startswith("_fsrpb_html.")]:
        del sys.modules[_k]
    spec = importlib.util.spec_from_file_location(
        "_fsrpb_html.operations", ROOT / "operations.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["_fsrpb_html.operations"] = m
    spec.loader.exec_module(m)
    return sys.modules["_fsrpb_html.ops_shift"]


def _digest(waiting_cases=None, notable_cases=None):
    return {
        "from": 1.0, "to": 2.0, "subject": "Shift summary: A to B",
        "handled": {"triaged": 9, "closed": 0, "handled": 0, "sent_to_you": 8,
                    "grouped": 0, "deferred": 0, "would_have_acted": 0, "reopened": 0},
        "waiting": {"total": len(waiting_cases or []), "cases": waiting_cases or []},
        "notable": {"total": len(notable_cases or []), "cases": notable_cases or []},
        "would_help": {"uncertain": 3, "with_help": 3,
                       "items": [{"label": "FortiSIEM",
                                  "problem": "FortiSIEM returned nothing", "cases": 3}]},
        "hunts": {"runs": 0, "findings": 0, "quiet": 0, "inconclusive": 0,
                  "failed": 0, "cases": []},
    }


def _case(name, prio=None, reasons=None, verdict=None, conf=None, iri=""):
    return {"record_name": name, "priority": prio, "reasons": reasons or [],
            "verdict": verdict, "confidence": conf, "action": None,
            "record_iri": iri, "at": 0}


def test_render_html_has_sections_as_markup(mod):
    d = _digest(waiting_cases=[_case("A waiting case", "P2", ["needs review"])])
    html = mod.render_html(d)
    assert "<div" in html                      # real markup, not newline-dependent
    assert "Shift summary" in html and "A to B" in html   # header band + date range
    for section in ("What the assistant handled",
                    "Waiting for you (1)", "Notable verdicts (0)",
                    "Would help most", "Scheduled hunts"):
        assert section in html, section
    assert ">P2<" in html                       # the priority badge
    assert "Triaged" in html and "Sent to you" in html    # the stat tiles


def test_render_html_escapes_record_names(mod):
    """A record name with markup must not inject into the email."""
    d = _digest(waiting_cases=[_case("<script>alert(1)</script> evil", "P1")])
    html = mod.render_html(d)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_render_html_empty_sections_render_a_line(mod):
    html = mod.render_html(_digest())
    assert "Nothing is waiting on you." in html
    assert "No confirmed or suspicious verdicts." in html


def test_case_name_links_to_record_with_base_url(mod):
    """With a base URL a case name is a link to its record; without one it is
    plain text (and a non-record IRI is left unlinked)."""
    d = _digest(waiting_cases=[
        _case("Linked case", "P2", iri="/api/3/alerts/abc-123")])
    linked = mod.render_html(d, base_url="https://soar.example.com/")
    assert 'href="https://soar.example.com/modules/alerts/abc-123"' in linked
    assert ">Linked case</a>" in linked
    # no base url -> the case name is not a link (no record link, no footer button)
    plain = mod.render_html(d)
    assert "<a href" not in plain
    assert "Linked case" in plain
    # base url but junk IRI -> the case name stays plain (the footer button is the
    # only link, so check the NAME specifically, not "<a href" anywhere)
    d2 = _digest(waiting_cases=[_case("No iri case", "P2", iri="")])
    assert ">No iri case</a>" not in mod.render_html(d2, base_url="https://soar.example.com")


def test_email_body_is_html_slack_keeps_text(mod):
    """_send_notification routes HTML to an email channel's send_email body and
    plain text to a non-email channel."""
    sched = sys.modules["_fsrpb_html.ops_scheduling"]
    captured = {}

    class _Mr:
        def __call__(self, path, method="GET", body=None, params=None):
            if path == "/api/integration/execute/":
                captured["body"] = body
                return {"status": "Success"}
            return {}

    def run_with(channel):
        captured.clear()
        import unittest.mock as um
        with um.patch.object(sched, "_require_transport", lambda *a, **k: (_Mr(), None)), \
             um.patch.object(sched, "_discover_notification_channels",
                             lambda mr: [{"connector": channel, "op": "send_email"
                                          if channel == "smtp" else "post_message",
                                          "label": channel}]):
            return sched._send_notification("Subj", "PLAIN BODY", "shift", "ref",
                                            "to@example.com", html="<b>HTML BODY</b>")

    res_email = run_with("smtp")
    assert res_email["ok"]
    params = captured["body"]["params"]
    assert params["body"] == "<b>HTML BODY</b>"
    assert params.get("content_type") == "text/html"

    res_slack = run_with("slack")
    assert res_slack["ok"]
    assert "<b>HTML BODY</b>" not in str(captured["body"]["params"])
    assert "PLAIN BODY" in str(captured["body"]["params"])
