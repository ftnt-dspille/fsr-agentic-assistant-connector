"""Comment on the record when an unattended run leaves it pending on an analyst.

On escalation (needs review, or an action waiting for approval) auto-triage adds
a comment to the record itself, so an analyst working the queue -- not the email
or the Monitor -- sees what is pending. It is opt-in (comment_on_escalation, off
by default, because it writes to the record), idempotent per session, and a
comment failure never fails triage.

These pin the contract:
  - off by default: no comment, status 'off'
  - on: one POST to /api/3/comments linked to the record (the <module> field is
    the record IRI), content carries the reviewer-facing reasons, no tool
    names/ids/JSON; status 'commented'
  - idempotent per session: a second call claims nothing, status 'duplicate'
  - a non-record IRI is left alone: status 'no_record'
"""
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


@pytest.fixture()
def autonomy(ops, tmp_path, monkeypatch):
    from storage import Storage
    import storage as storage_mod
    s = Storage(tmp_path / "s.db")
    monkeypatch.setattr(storage_mod, "default_storage", lambda: s)
    sys.modules["_fsrpb_conn.storage"] = storage_mod
    return sys.modules["_fsrpb_conn.ops_autonomy"]


class _Mr:
    """A crudhub double capturing the POSTs it is given."""

    def __init__(self):
        self.posts = []

    def __call__(self, path, method="GET", body=None, params=None):
        if method == "POST":
            self.posts.append({"path": path, "body": body})
        return {}


def _card(reasons=None, module="alerts"):
    return {"record": {"module": module, "name": "A suspicious alert"},
            "reasons": reasons or ["The verdict needs review: suspicious, 40% confident.",
                                   "1 action waiting for approval."]}


def _patch_mr(autonomy, monkeypatch, mr):
    monkeypatch.setattr(autonomy, "_require_transport",
                        lambda *a, **k: (mr, None))


def test_off_by_default_no_comment(autonomy, monkeypatch):
    mr = _Mr()
    _patch_mr(autonomy, monkeypatch, mr)
    status = autonomy._comment_on_escalation(
        {}, "/api/3/alerts/abc-123", _card(), "sess:1")
    assert status == "off"
    assert mr.posts == []


def test_on_posts_one_comment_linked_to_the_record(autonomy, monkeypatch):
    mr = _Mr()
    _patch_mr(autonomy, monkeypatch, mr)
    status = autonomy._comment_on_escalation(
        {"comment_on_escalation": True}, "/api/3/alerts/abc-123", _card(), "sess:2")
    assert status == "commented"
    assert len(mr.posts) == 1
    post = mr.posts[0]
    assert post["path"] == "/api/3/comments"
    # the record relationship is the <module> field set to the record IRI
    assert post["body"]["alerts"] == "/api/3/alerts/abc-123"
    content = post["body"]["content"]
    assert "needs your attention" in content
    assert "on this alert." in content     # singular module noun, not "alerts"
    assert "suspicious, 40% confident" in content          # a reviewer-facing reason
    assert "1 action waiting for approval" in content       # the approval-park case
    # no tool names / ids / JSON paths leak into the record
    for leak in ("auto_triage", "session_id", "disposition", "{", "}"):
        assert leak not in content


def test_idempotent_per_session(autonomy, monkeypatch):
    mr = _Mr()
    _patch_mr(autonomy, monkeypatch, mr)
    cfg = {"comment_on_escalation": "true"}
    first = autonomy._comment_on_escalation(cfg, "/api/3/alerts/x-9", _card(), "sess:3")
    second = autonomy._comment_on_escalation(cfg, "/api/3/alerts/x-9", _card(), "sess:3")
    assert first == "commented"
    assert second == "duplicate"
    assert len(mr.posts) == 1           # the retry posted nothing


def test_non_record_iri_is_left_alone(autonomy, monkeypatch):
    mr = _Mr()
    _patch_mr(autonomy, monkeypatch, mr)
    status = autonomy._comment_on_escalation(
        {"comment_on_escalation": True}, "not-a-record", _card(), "sess:4")
    assert status == "no_record"
    assert mr.posts == []
