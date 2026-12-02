"""Edit a connector configuration without wiping its write-only secrets (Q8).

The platform stores a connector configuration as ONE document and a PUT
replaces it whole. A password-type field (the LLM API keys, the SOAR
credentials) that is missing from the PUT, empty in it, or the literal "NULL"
sentinel a create response hands back is stored as exactly that: the key is
erased and the connector's health check then fails with "<field> is not
configured". Reads are fine: the list and the single-record GET both return
the encrypted value, and re-sending that value unchanged keeps the secret.

So the defect is in the writer, never the platform read. Every in-repo path
that edits a config goes through here:

* `merge_config(before, changes)`: start from the stored config, overlay only
  the fields the caller names. A field not named is preserved by construction.
* `guard_config_write(before, payload)`: refuse a payload that would blank,
  drop or "NULL" a secret the stored config has set. Names only, never values.
* `safe_upsert(...)`: read, merge, guard, write, read back and fail loudly if a
  secret did not survive. Clearing a secret on purpose is `clear=[name]`.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

INFO_JSON = (Path(__file__).resolve().parent.parent
             / "connector-fsr-agentic-assistant" / "info.json")
CONNECTOR = "connector-fsr-agentic-assistant"
NULL_SENTINEL = "NULL"


class SecretWipeError(RuntimeError):
    """A write would erase, or did erase, a write-only config field."""


def secret_fields(info_path: Path | None = None) -> set[str]:
    """Names of the password-type config fields declared in info.json (also
    those nested under an onchange map). Operation parameters are excluded."""
    info = json.loads((info_path or INFO_JSON).read_text())
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "password" and node.get("name"):
                found.add(node["name"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(info.get("configuration") or {})
    return found


def _has_value(v: Any) -> bool:
    return isinstance(v, str) and v != "" and v != NULL_SENTINEL


def _secrets_for(connector: str) -> set[str]:
    """info.json is this connector's schema; another connector has no declared secrets here."""
    return secret_fields() if connector == CONNECTOR else set()


def merge_config(before: dict, changes: dict) -> dict:
    """The stored config with only `changes` overlaid."""
    merged = dict(before or {})
    merged.update(changes or {})
    return merged


def guard_config_write(before: dict | None, payload: dict, *,
                       clear: Iterable[str] = (),
                       secrets: set[str] | None = None) -> None:
    """Raise SecretWipeError when `payload` would blank a secret `before` has set.

    A stored value of "NULL" means the read was masked: re-sending it would
    overwrite the credential with the four letters, so that is refused too.
    `clear` names the secrets the caller means to erase."""
    secrets = secret_fields() if secrets is None else secrets
    clear = set(clear)
    before = before or {}
    bad: list[str] = []
    for name in sorted(secrets):
        if name in clear:
            continue
        if before.get(name) == NULL_SENTINEL:
            bad.append(f"{name} (the read came back as the masked 'NULL' sentinel)")
        elif _has_value(before.get(name)) and not _has_value(payload.get(name)):
            how = "missing from" if name not in payload else "blank or NULL in"
            bad.append(f"{name} ({how} the write)")
    if bad:
        raise SecretWipeError(
            "refusing to write the configuration: it would erase " + "; ".join(bad)
            + ". Start from the stored config (merge_config / safe_upsert) and "
              "change only the fields you mean to; pass clear=[...] to erase a "
              "secret on purpose.")


def _stored_row(client, connector: str, name: str) -> dict | None:
    for row in client.connectors.list_configurations(connector=connector, name=name):
        data = row.model_dump() if hasattr(row, "model_dump") else dict(row)
        if data.get("name") == name:
            return data
    return None


def safe_upsert(client, connector: str, changes: dict, *, name: str,
                default: bool = False, replace: bool = False,
                clear: Iterable[str] = (), before: dict | None = None,
                secrets: set[str] | None = None, **kw) -> Any:
    """Create or update config `name`, preserving every field not in `changes`.

    `before` is the stored config when the caller already read it. `replace=True`
    sends `changes` as the whole config (the old behaviour) but still guards
    secrets. After the write the config is read back and a secret that was set
    and is now empty raises SecretWipeError."""
    secrets = _secrets_for(connector) if secrets is None else secrets
    clear = tuple(clear)
    if before is None:
        row = _stored_row(client, connector, name)
        before = (row or {}).get("config") or {}
    payload = dict(changes) if replace else merge_config(before, changes)
    for c in clear:
        payload[c] = ""
    guard_config_write(before, payload, clear=clear, secrets=secrets)
    kw.setdefault("validate", False)
    res = client.connectors.upsert_configuration(
        connector, payload, name=name, default=default, **kw)
    after = ((_stored_row(client, connector, name) or {}).get("config")) or {}
    lost = sorted(s for s in secrets
                  if s not in clear and _has_value(before.get(s)) and not _has_value(after.get(s)))
    if lost:
        raise SecretWipeError(
            f"configuration {name!r} was saved but read back without: {', '.join(lost)}. "
            "Restore the secret(s) before anything else uses this config.")
    return res
