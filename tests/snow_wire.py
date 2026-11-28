"""The ServiceNow connector's wire behaviour, replayed against a real HTTP server.

`WireClient.connectors.execute(...)` does for each operation what the installed
connector (servicenow 3.7.0) does on the wire, read from its own code:

  create_new_record          POST  <host>/api/now/table/<table>      body = json(value)
  advance_search             GET   <host>/api/now/table/<table>?<adv_query>[&sysparm_limit=N]
  update_servicenow_incident PUT   <host>/api/now/table/incident/<sys_id>
                             body = every non-blank param (sys_id and other_fields keys
                             included) updated with other_fields; a non-int `state` is
                             looked up in state_mapping.conf's [DEFAULT] by NAME
  delete_SIR                 DELETE <host>/api/now/table/<table>/<sys_id>  (204 -> Success)
  health                     GET   <host>/api/now/table/incident?sysparm_limit=1

Errors become `ok=False` with the connector's own message shape. The real
connector forces https; here the base URL is given whole so a test can use
plain http on a loopback port (one test uses TLS).
"""
from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.request
from types import SimpleNamespace

# state_mapping.conf [DEFAULT], as installed
STATE_NAMES = {"New": 1, "In Progress": 2, "On Hold": 3, "Resolved": 6, "Closed": 7, "Canceled": 8}


class ConnectorError(Exception):
    pass


class WireClient:
    def __init__(self, base: str, user: str, password: str, *, verify: bool = True):
        self.base, self.user, self.password = base.rstrip("/"), user, password
        self.connectors = self
        self.ctx = None if verify else ssl._create_unverified_context()
        self.calls: list[tuple[str, str]] = []

    # -- http ---------------------------------------------------------------
    def _req(self, method: str, url: str, body: bytes | None = None):
        r = urllib.request.Request(url, data=body, method=method)
        tok = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        r.add_header("Authorization", f"Basic {tok}")
        r.add_header("content-type", "application/json")
        r.add_header("accept", "application/json")
        self.calls.append((method, url.replace(self.base, "")))
        try:
            with urllib.request.urlopen(r, context=self.ctx, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    # -- connector surface ----------------------------------------------------
    def execute(self, connector, op, *, config=None, params=None, **_):
        try:
            return SimpleNamespace(ok=True, data=getattr(self, "_op_" + op)(dict(params or {})), message="")
        except ConnectorError as e:
            return SimpleNamespace(ok=False, data=None, message=str(e))
        except AttributeError as e:
            if "_op_" in str(e):
                return SimpleNamespace(ok=False, data=None, message=f"no such op {op}")
            raise

    def configurations(self, connector):
        return [SimpleNamespace(name="mock", config_id="c1", default=True)]

    def healthcheck(self, connector, *, config=None, **_):
        status, body = self._req("GET", f"{self.base}/api/now/table/incident?sysparm_limit=1")
        ok = status < 400 and "error" not in json.loads(body or b"{}")
        return SimpleNamespace(status="Available" if ok else "Disconnected",
                               message="" if ok else body.decode()[:200])

    # -- operations -----------------------------------------------------------
    def _table(self, t: str) -> str:
        return f"{self.base}/api/now/table/{t}"

    def _json(self, status: int, body: bytes):
        data = json.loads(body) if body else {}
        if "error" in data:
            raise ConnectorError(str(data))
        return data

    def _op_create_new_record(self, p):
        status, body = self._req("POST", self._table(p["table_name"]), json.dumps(p["value"]).encode())
        if status == 400:
            raise ConnectorError("Invalid input for creating record in ServiceNow")
        return self._json(status, body)

    def _op_advance_search(self, p):
        q = "?" + p["adv_query"] + (("&sysparm_limit=" + str(p["sysparm_limit"])) if p.get("sysparm_limit") else "")
        status, body = self._req("GET", self._table(p["table_name"]) + q)
        if status >= 400:
            raise ConnectorError(f"Response with status code : {status} with reason {body.decode()}")
        return self._json(status, body)

    def _op_update_servicenow_incident(self, p):
        other = p.get("other_fields") or {}
        payload = {k: v for k, v in p.items() if v != "" and v is not None}   # build_payload
        payload.update(other)
        if "state" in payload and not isinstance(payload["state"], int):
            try:
                payload["state"] = int(STATE_NAMES[payload["state"]])         # config['DEFAULT'][state]
            except KeyError as e:
                raise ConnectorError(e)
        status, body = self._req("PUT", self._table("incident") + "/" + p["sys_id"], json.dumps(payload).encode())
        if status == 400:
            raise ConnectorError("Invalid input for creating record in ServiceNow")
        return self._json(status, body)

    def _op_delete_SIR(self, p):
        status, body = self._req("DELETE", self._table(p["table_name"]) + "/" + p["sir_sys_id"])
        if status >= 400:
            raise ConnectorError(f"Response with status code : {status} with reason {body.decode()}")
        return {"Status": "Success", "Message": "Executed successfully"}
