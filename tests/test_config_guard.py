"""Q8: editing a connector configuration must not erase its write-only secrets.

The platform stores a config as one document and a PUT replaces it whole, so a
password-type field that the write leaves out, blanks, or sends as the masked
"NULL" sentinel is erased. A fake platform with exactly that behaviour pins the
helper every in-repo config writer goes through (scripts/config_guard.py).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONNECTOR = "connector-fsr-agentic-assistant"
STORED_KEY = "enc:stored-api-key-ciphertext"


def _mod():
    spec = importlib.util.spec_from_file_location(
        "config_guard", ROOT / "scripts" / "config_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Connectors:
    """A platform that REPLACES the config on write, like the real one."""

    def __init__(self, config):
        self.row = {"name": "scratch", "config_id": "id-1", "default": False,
                    "config": dict(config)}
        self.writes = []

    def list_configurations(self, *, connector=None, name=None, **_):
        return [dict(self.row)] if name in (None, self.row["name"]) else []

    def upsert_configuration(self, connector, cfg, *, name, default=False, **kw):
        self.writes.append(dict(cfg))
        self.row["config"] = dict(cfg)
        return {"config_id": "id-1"}


class _Client:
    def __init__(self, config):
        self.connectors = _Connectors(config)


def _stored():
    return {"llm_provider": "anthropic", "anthropic_api_key": STORED_KEY,
            "model": "m-old", "reviewer_roles": "Reviewer"}


def test_secret_fields_come_from_info_json():
    secrets = _mod().secret_fields()
    assert {"anthropic_api_key", "openai_api_key", "soar_password"} <= secrets
    assert "reviewer_roles" not in secrets and "model" not in secrets


def test_partial_write_keeps_the_stored_secret_and_untouched_fields():
    mod = _mod()
    client = _Client(_stored())
    mod.safe_upsert(client, CONNECTOR, {"reviewer_roles": "Reviewer,Lead"}, name="scratch")
    after = client.connectors.row["config"]
    assert after["anthropic_api_key"] == STORED_KEY
    assert after["model"] == "m-old"
    assert after["reviewer_roles"] == "Reviewer,Lead"


@pytest.mark.parametrize("bad", ["", "NULL", None])
def test_a_write_that_blanks_a_set_secret_is_refused_before_it_is_sent(bad):
    mod = _mod()
    client = _Client(_stored())
    payload = {**_stored(), "anthropic_api_key": bad}
    with pytest.raises(mod.SecretWipeError, match="anthropic_api_key"):
        mod.guard_config_write(_stored(), payload)
    with pytest.raises(mod.SecretWipeError):
        mod.safe_upsert(client, CONNECTOR, {"anthropic_api_key": bad}, name="scratch")
    assert client.connectors.writes == [], "nothing may reach the platform"
    assert client.connectors.row["config"]["anthropic_api_key"] == STORED_KEY


def test_a_masked_read_is_refused():
    mod = _mod()
    masked = {**_stored(), "anthropic_api_key": "NULL"}
    with pytest.raises(mod.SecretWipeError, match="NULL"):
        mod.guard_config_write(masked, masked)


def test_the_error_names_fields_never_values():
    mod = _mod()
    with pytest.raises(mod.SecretWipeError) as e:
        mod.guard_config_write(_stored(), {"model": "x"})
    assert STORED_KEY not in str(e.value)


def test_clearing_a_secret_on_purpose_is_allowed():
    mod = _mod()
    client = _Client(_stored())
    mod.safe_upsert(client, CONNECTOR, {}, name="scratch", clear=["anthropic_api_key"])
    assert client.connectors.row["config"]["anthropic_api_key"] == ""


def test_readback_failure_is_loud():
    """A platform that drops the secret on save despite a good payload."""
    mod = _mod()
    client = _Client(_stored())

    def lossy(connector, cfg, *, name, default=False, **kw):
        client.connectors.row["config"] = {k: v for k, v in cfg.items()
                                           if k != "anthropic_api_key"}
        return {}

    client.connectors.upsert_configuration = lossy
    with pytest.raises(mod.SecretWipeError, match="read back without"):
        mod.safe_upsert(client, CONNECTOR, {"model": "m-new"}, name="scratch")


def test_a_new_config_with_no_stored_row_is_written_as_given():
    mod = _mod()
    client = _Client({})
    client.connectors.row["name"] = "other"
    mod.safe_upsert(client, CONNECTOR, {"llm_provider": "anthropic",
                                        "anthropic_api_key": "k1"}, name="other")
    assert client.connectors.row["config"]["anthropic_api_key"] == "k1"
