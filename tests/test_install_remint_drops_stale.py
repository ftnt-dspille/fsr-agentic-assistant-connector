"""A $replace install of a version the box already has is re-minted by the platform as the
next version, BESIDE the old install; both carry a default config and every call then fails
with INTEGRATION-13 (multiple default configurations). The installer removes the stale one."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MAKELEVEL", "1")  # the script refuses a direct run; under make this is set

from scripts import install_to_fsr as inst  # noqa: E402


class FakeConns:
    def __init__(self, client):
        self.client = client

    def install_from_file(self, *a, **k):
        self.client.rows.append({"id": 2, "name": inst.NAME, "version": "0.6.39",
                                 "configuration": [{"name": "live", "default": True}]})

    def clear_cache(self):
        pass

    def resolve_version(self, _name):
        return max(r["version"] for r in self.client.rows)

    def republish(self, _name):
        return {"dev_id": 1}


class FakeClient:
    base_url = "https://fortisoar.example.com"

    def __init__(self, rows):
        self.rows = rows
        self.deleted = []
        self.connectors = FakeConns(self)

    def get(self, _path):
        return {"data": list(self.rows)}

    def delete(self, path):
        cid = int(path.split("/connectors/")[1].split("/")[0])
        self.deleted.append(cid)
        self.rows = [r for r in self.rows if r["id"] != cid]


def _old(default=True):
    return {"id": 1, "name": inst.NAME, "version": "0.6.38",
            "configuration": [{"name": "live", "default": default}]}


def test_main_remint_leaves_one_install(monkeypatch, tmp_path):
    client = FakeClient([_old()])
    monkeypatch.setattr(inst.EnvConfig, "from_env", staticmethod(lambda: type("E", (), {"client": lambda self, **k: client})()))
    monkeypatch.setattr(inst, "_version", lambda: "0.6.38")
    tgz = tmp_path / "c.tgz"
    tgz.write_bytes(b"x")
    assert inst.main(["--tarball", str(tgz)]) == 0
    assert client.deleted == [1]
    assert [r["version"] for r in client.rows] == ["0.6.39"]


def test_keeps_old_install_when_new_one_has_no_default():
    client = FakeClient([_old(), {"id": 2, "name": inst.NAME, "version": "0.6.39",
                                  "configuration": [{"name": "live", "default": False}]}])
    assert inst.drop_stale_installs(client, "0.6.39") == []
    assert client.deleted == []


def test_no_remint_deletes_nothing(monkeypatch, tmp_path):
    client = FakeClient([])
    monkeypatch.setattr(inst.EnvConfig, "from_env", staticmethod(lambda: type("E", (), {"client": lambda self, **k: client})()))
    monkeypatch.setattr(inst, "_version", lambda: "0.6.39")
    tgz = tmp_path / "c.tgz"
    tgz.write_bytes(b"x")
    assert inst.main(["--tarball", str(tgz)]) == 0
    assert client.deleted == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
