#!/usr/bin/env python3
"""A mock ServiceNow Table API, for planted-needle runs when no real instance is up.

Stdlib only (it runs on the box's own Python), so the experimental box's
ServiceNow connector can be pointed at it with nothing else installed.

Covers exactly what the connector (servicenow 3.7.0, read from an installed
copy) calls for the planter and the agent's ServiceNow operations:

  GET    /api/now/table/<t>?<query>      list: search_record, advance_search,
                                         fetch_incidents, check_health (limit=1)
  GET    /api/now/table/<t>/<sys_id>     one record
  POST   /api/now/table/<t>              create_new_record, create_incident, create_SIR
  PUT    /api/now/table/<t>/<sys_id>     update_servicenow_ticket / _incident
  PATCH  (same path, accepted as PUT)
  DELETE /api/now/table/<t>/<sys_id>     delete_SIR (204)
  POST   /oauth_token.do                 OAuth Authentication health + refresh

Browser pages (mock_servicenow_ui.py, read-only, session cookie after a form login with the
same user): /login.do, /incident_list.do (sysparm_query=active=true|false, sysparm_search),
/incident.do?sys_id=, /nav_to.do?uri=, /logout.do. Work notes and comments are journalled, so
the incident page shows every entry the way an instance's activity stream does.

Shapes taken from the connector's own code and info.json output schemas:
  * every success body is {"result": <record or [records]>}; a create is 201,
    an update 200, a delete 204 with no body;
  * the connector always builds `https://<host>/api/now/table/<table>`, so the
    server must speak TLS (`--tls`, self-signed, with verify_ssl off on the config);
  * the connector's list call appends the raw `adv_query` string and
    `&sysparm_limit=N`: only `sysparm_query` (encoded query: `^` AND, `^OR`,
    `=`, `!=`, `LIKE`, `STARTSWITH`, `ORDERBYDESC`) and a plain `field=value`
    parameter filter; a value carrying `^` as a plain parameter is NOT parsed
    (observed live, see planter.find), the unfiltered first page comes back;
  * a record carries all 93 incident columns from the connector's output schema
    (`mock_servicenow_incident.json`), blanks as empty strings, two reference
    columns as {"link", "value"}.

Shapes NOT confirmed against a real instance (named so a first live run can
check them): the error body and status of a 401/403/404 (the standard
{"error": {"message", "detail"}, "status": "failure"} is assumed), the priority
derivation (fixed "4" unless set), the exact data-policy status for a close
without a resolution code (403 assumed; the message text is what the planter
matches), and the order of an unordered list (insertion order, oldest first,
as the roadmap records for the real one).

Roles: like the integration user the planter was proven with, the mock refuses
DELETE on `incident` (403) and allows it on `sn_si_incident`; `--delete-tables`
changes that. A close (`state` 6 or 7) needs `close_code` from `--close-codes`
and `close_notes`, as the instance's data policy did.

    python3 mock_servicenow.py --port 18443 --tls --user U --password P
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import ssl
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mock_servicenow_ui as UI  # noqa: E402  (next to this file, deployed with it)

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(HERE, "mock_servicenow_incident.json")
CLOSED_STATES = ("6", "7")
# Older releases' codes, then the ones current releases (Washington and later) use.
DEFAULT_CLOSE_CODES = ("Resolved by caller", "Solved (Permanently)", "Solved (Work Around)",
                       "Solution provided", "Workaround provided", "Duplicate", "Known error",
                       "No resolution provided", "Resolved by change", "Resolved by problem",
                       "Resolved by request", "User error")
# sys_user rows a caller lookup (search_record on sys_user by user_name) must find.
DEFAULT_USERS = ("fortisoc.api",)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


class Store:
    """Tables of records, kept in insertion order."""

    def __init__(self, close_codes=DEFAULT_CLOSE_CODES, delete_tables=("sn_si_incident",),
                 persist: str | None = None):
        self.tables: dict[str, dict[str, dict]] = {}
        # sys_id -> [{"field": "work_notes"|"comments", "value", "at"}]: journal fields keep every
        # entry, like an instance's activity stream; the record itself holds the latest value.
        self.journal: dict[str, list[dict]] = {}
        self.persist = persist
        self.close_codes = tuple(close_codes)
        self.delete_tables = set(delete_tables)
        self.lock = threading.Lock()
        self._n = 10000
        with open(TEMPLATE_PATH) as f:
            self.template = json.load(f)
        self._load()

    # -- persistence: a standing mock keeps its tickets across a restart ---
    def _load(self) -> None:
        if not self.persist or not os.path.exists(self.persist):
            return
        with open(self.persist) as f:
            data = json.load(f)
        self.tables = data.get("tables", {})
        self.journal = data.get("journal", {})
        self._n = max(int(data.get("n", 0)), self._n)

    def _save(self) -> None:
        """Write the whole store atomically (temp file, then rename); the caller holds the lock."""
        if not self.persist:
            return
        tmp = f"{self.persist}.tmp"
        with open(tmp, "w") as f:
            json.dump({"n": self._n, "tables": self.tables, "journal": self.journal}, f)
        os.replace(tmp, self.persist)

    def _journal(self, sys_id: str, body: dict) -> None:
        for field in ("work_notes", "comments"):
            if body.get(field):
                self.journal.setdefault(sys_id, []).append({"field": field, "value": str(body[field]), "at": _now()})

    # -- records ---------------------------------------------------------
    def create(self, table: str, body: dict) -> dict:
        with self.lock:
            self._n += 1
            rec = json.loads(json.dumps(self.template))
            sid = uuid.uuid4().hex
            prefix = "SIR" if table == "sn_si_incident" else "INC"
            now = _now()
            rec.update({"sys_id": sid, "number": f"{prefix}{self._n:07d}", "active": "true",
                        "state": "1", "priority": "4", "urgency": "3", "impact": "3",
                        "sys_created_on": now, "sys_updated_on": now, "sys_mod_count": "0",
                        "sys_class_name": table, "opened_at": now})
            for k, v in body.items():
                if k == "sys_id":
                    continue
                rec[k] = str(v) if isinstance(v, (int, float)) else v
            self.tables.setdefault(table, {})[sid] = rec
            self._journal(sid, body)
            self._save()
            return rec

    def ensure_users(self, names) -> None:
        """Seed a sys_user row for each user_name not already there."""
        have = {r.get("user_name") for r in self.tables.get("sys_user", {}).values()}
        for name in names:
            if name and name not in have:
                with self.lock:
                    sid = uuid.uuid4().hex
                    self.tables.setdefault("sys_user", {})[sid] = {
                        "sys_id": sid, "user_name": name, "name": name, "active": "true",
                        "sys_created_on": _now(), "sys_class_name": "sys_user"}
                    self._save()

    def update(self, table: str, sys_id: str, body: dict):
        """(record, None) or (None, (status, message, detail))."""
        with self.lock:
            rec = self.tables.get(table, {}).get(sys_id)
            if rec is None:
                return None, (404, "No Record found", "Record doesn't exist or ACL restricts the record retrieval")
            merged = dict(rec)
            for k, v in body.items():
                if k not in ("sys_id", "number"):
                    merged[k] = str(v) if isinstance(v, (int, float)) else v
            if str(merged.get("state")) in CLOSED_STATES and str(rec.get("state")) not in CLOSED_STATES:
                if merged.get("close_code") not in self.close_codes:
                    return None, (403, "Data Policy Exception",
                                  "Data Policy Exception: The following fields are mandatory: Resolution code")
                if not merged.get("close_notes"):
                    return None, (403, "Data Policy Exception",
                                  "Data Policy Exception: The following fields are mandatory: Resolution notes")
                merged["active"] = "false"
                merged["closed_at"] = _now()
            merged["sys_updated_on"] = _now()
            merged["sys_mod_count"] = str(int(rec.get("sys_mod_count") or 0) + 1)
            rec.clear()
            rec.update(merged)
            self._journal(sys_id, body)
            self._save()
            return rec, None

    def delete(self, table: str, sys_id: str):
        with self.lock:
            if table not in self.delete_tables:
                return (403, "User Not Authorized", "Delete operation on this table is not permitted for this user")
            if sys_id not in self.tables.get(table, {}):
                return (404, "No Record found", "Record doesn't exist or ACL restricts the record retrieval")
            del self.tables[table][sys_id]
            self._save()
            return None

    def list(self, table: str, params: dict) -> list[dict]:
        rows = list(self.tables.get(table, {}).values())
        encoded = (params.get("sysparm_query") or [""])[0]
        plain = {k: v[0] for k, v in params.items()
                 if not k.startswith("sysparm_") and "^" not in v[0]}
        for k, v in plain.items():
            rows = [r for r in rows if str(r.get(k, "")) == v]
        rows = apply_encoded_query(rows, encoded)
        limit = (params.get("sysparm_limit") or ["10000"])[0]
        offset = (params.get("sysparm_offset") or ["0"])[0]
        lo = int(offset) if offset.isdigit() else 0
        hi = lo + (int(limit) if limit.isdigit() else 10000)
        return rows[lo:hi]


def _val(rec: dict, field: str) -> str:
    v = rec.get(field, "")
    return str(v.get("value", "")) if isinstance(v, dict) else str(v)


def apply_encoded_query(rows: list[dict], q: str) -> list[dict]:
    """ServiceNow encoded query: terms joined by `^` (AND) or `^OR` (OR with the
    previous term); `ORDERBY<f>` / `ORDERBYDESC<f>` order the result."""
    if not q:
        return rows
    order: tuple[str, bool] | None = None
    groups: list[list[tuple[str, str, str]]] = []   # OR-groups ANDed together
    for part in re.split(r"\^(?!OR(?!DERBY))", q):
        terms = []
        for t in part.split("^OR"):
            m = re.match(r"^ORDERBY(DESC)?(\w+)$", t)
            if m:
                order = (m.group(2), bool(m.group(1)))
                continue
            m = re.match(r"^(\w+?)(!=|=|LIKE|NOTLIKE|STARTSWITH|ENDSWITH)(.*)$", t)
            if m:
                terms.append((m.group(1), m.group(2), m.group(3)))
        if terms:
            groups.append(terms)

    def hit(rec: dict, term) -> bool:
        f, op, want = term
        got = _val(rec, f)
        return {"=": got == want, "!=": got != want, "LIKE": want.lower() in got.lower(),
                "NOTLIKE": want.lower() not in got.lower(), "STARTSWITH": got.startswith(want),
                "ENDSWITH": got.endswith(want)}[op]

    out = [r for r in rows if all(any(hit(r, t) for t in g) for g in groups)]
    if order:
        out.sort(key=lambda r: _val(r, order[0]), reverse=order[1])
    return out


UI_PATHS = ("/", "/login.do", "/logout.do", "/incident_list.do", "/incident.do", "/nav_to.do", "/navpage.do")


def make_handler(store: Store, user: str, password: str):
    token = "mock-" + uuid.uuid4().hex
    sessions: dict[str, str] = {}  # browser session cookie -> user name

    class H(BaseHTTPRequestHandler):
        server_version = "mock-servicenow"

        def log_message(self, *a):  # quiet
            pass

        # -- plumbing ----------------------------------------------------
        def _send(self, status: int, body=None):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if data:
                self.send_header("Content-Type", "application/json;charset=UTF-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _error(self, status: int, message: str, detail: str):
            self._send(status, {"error": {"message": message, "detail": detail}, "status": "failure"})

        def _authed(self) -> bool:
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                except Exception:  # noqa: BLE001
                    return False
                return u == user and p == password
            return h == f"Bearer {token}"

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                obj = json.loads(raw or b"{}")
            except ValueError:
                return None
            return obj if isinstance(obj, dict) else None

        def _route(self):
            u = urlparse(self.path)
            m = re.match(r"^/api/now/table/([A-Za-z0-9_]+)(?:/([0-9a-fA-F]{32}))?/?$", u.path)
            return u, m

        def _gate(self) -> bool:
            if self._authed():
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'BASIC realm="Service-now"')
            data = json.dumps({"error": {"message": "User Not Authenticated",
                                         "detail": "Required to provide Auth information"},
                               "status": "failure"}).encode()
            self.send_header("Content-Type", "application/json;charset=UTF-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return False

        # -- browser pages -----------------------------------------------
        def _html(self, status: int, page: str, headers: dict | None = None):
            data = page.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html;charset=UTF-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, where: str, headers: dict | None = None):
            self.send_response(302)
            self.send_header("Location", where)
            self.send_header("Content-Length", "0")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()

        def _session_user(self) -> str | None:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "JSESSIONID" and v in sessions:
                    return sessions[v]
            return None

        def _ui_get(self, u) -> None:
            q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
            if u.path in ("/nav_to.do", "/navpage.do"):  # instance deep links: nav_to.do?uri=incident.do?sys_id=...
                uri = q.get("uri", "incident_list.do").lstrip("/")
                return self._redirect("/" + (uri if uri.split("?")[0] in ("incident.do", "incident_list.do") else "incident_list.do"))
            if u.path == "/logout.do":
                for part in (self.headers.get("Cookie") or "").split(";"):
                    sessions.pop(part.strip().partition("=")[2], None)
                return self._redirect("/login.do", {"Set-Cookie": "JSESSIONID=; Path=/; Max-Age=0"})
            if u.path == "/":
                return self._redirect("/incident_list.do")
            who = self._session_user()
            if u.path == "/login.do":
                return self._redirect("/incident_list.do") if who else self._html(200, UI.login_page(next_url=q.get("next", "")))
            if not who:
                return self._redirect("/login.do?next=" + quote(u.path + ("?" + u.query if u.query else ""), safe=""))
            if u.path == "/incident.do":
                page = UI.incident_form(store, who, q.get("sys_id", ""))
                if page is None:
                    return self._html(404, UI._shell(who, "all", "Record not found", "<div class='empty'>Record not found</div>"))
                return self._html(200, page)
            return self._html(200, UI.incident_list(store, who, q.get("sysparm_query", ""), q.get("sysparm_search", "")))

        def _ui_login(self) -> None:
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(),
                                                 keep_blank_values=True).items()}
            nxt = form.get("next", "")
            if form.get("user_name") != user or form.get("user_password") != password:
                return self._html(200, UI.login_page("User name or password invalid", nxt))
            sid = uuid.uuid4().hex
            sessions[sid] = user
            dest = nxt if nxt.startswith("/") and not nxt.startswith("//") and urlparse(nxt).path in UI_PATHS else "/incident_list.do"
            self._redirect(dest, {"Set-Cookie": f"JSESSIONID={sid}; Path=/; HttpOnly; SameSite=Lax"})

        # -- verbs -------------------------------------------------------
        def do_GET(self):
            u = urlparse(self.path)
            if u.path in UI_PATHS:
                return self._ui_get(u)
            if not self._gate():
                return
            u, m = self._route()
            if not m:
                return self._error(404, "Invalid table or path", "no such endpoint")
            table, sid = m.group(1), m.group(2)
            if sid:
                rec = store.tables.get(table, {}).get(sid)
                if rec is None:
                    return self._error(404, "No Record found",
                                       "Record doesn't exist or ACL restricts the record retrieval")
                return self._send(200, {"result": rec})
            params = {k: [unquote(x) for x in v] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
            self._send(200, {"result": store.list(table, params)})

        def do_POST(self):
            u = urlparse(self.path)
            if u.path == "/login.do":
                return self._ui_login()
            if u.path == "/oauth_token.do":
                form = parse_qs((self.rfile.read(int(self.headers.get("Content-Length") or 0))).decode())
                ok = (form.get("username", [""])[0] == user and form.get("password", [""])[0] == password) \
                    or "refresh_token" in form
                if not ok:
                    return self._error(401, "access_denied", "invalid credentials")
                return self._send(200, {"access_token": token, "refresh_token": "mock-refresh",
                                        "scope": "useraccount", "token_type": "Bearer", "expires_in": 1799})
            if not self._gate():
                return
            _, m = self._route()
            if not m or m.group(2):
                return self._error(404, "Invalid table or path", "no such endpoint")
            body = self._body()
            if not body:
                return self._error(400, "Invalid input", "request body is empty or not a JSON object")
            self._send(201, {"result": store.create(m.group(1), body)})

        def do_PUT(self):
            if not self._gate():
                return
            _, m = self._route()
            if not m or not m.group(2):
                return self._error(404, "Invalid table or path", "no such endpoint")
            body = self._body()
            if body is None:
                return self._error(400, "Invalid input", "request body is not a JSON object")
            rec, err = store.update(m.group(1), m.group(2), body)
            if err:
                return self._error(*err)
            self._send(200, {"result": rec})

        do_PATCH = do_PUT

        def do_DELETE(self):
            if not self._gate():
                return
            _, m = self._route()
            if not m or not m.group(2):
                return self._error(404, "Invalid table or path", "no such endpoint")
            err = store.delete(m.group(1), m.group(2))
            if err:
                return self._error(*err)
            self._send(204)

    return H


def make_server(host: str, port: int, *, user: str, password: str, store: Store | None = None,
                tls: tuple[str, str] | None = None) -> ThreadingHTTPServer:
    """Build (not start) the server; `tls` is (certfile, keyfile). port 0 picks a free one."""
    store = store or Store()
    srv = ThreadingHTTPServer((host, port), make_handler(store, user, password))
    srv.store = store  # type: ignore[attr-defined]
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18443)
    ap.add_argument("--user", default=os.environ.get("MOCK_SNOW_USER", "mock-user"))
    ap.add_argument("--password", default=os.environ.get("MOCK_SNOW_PASSWORD"))
    ap.add_argument("--tls", action="store_true", help="serve HTTPS (the connector requires it)")
    ap.add_argument("--cert", default="mock_snow.crt")
    ap.add_argument("--key", default="mock_snow.key")
    ap.add_argument("--close-codes", default="|".join(DEFAULT_CLOSE_CODES),
                    help="resolution codes the close data policy accepts, `|` separated")
    ap.add_argument("--delete-tables", default="sn_si_incident",
                    help="tables the user may DELETE from, comma separated (default: the security incident table only)")
    ap.add_argument("--persist", default=None,
                    help="a JSON file the store is loaded from and saved to on every write, so a restart keeps its tickets")
    ap.add_argument("--users", default=",".join(DEFAULT_USERS),
                    help="sys_user user_names to seed, comma separated (callers a playbook looks up)")
    a = ap.parse_args(argv)
    if not a.password:
        raise SystemExit("--password (or MOCK_SNOW_PASSWORD) is required")
    store = Store(close_codes=a.close_codes.split("|"),
                  delete_tables=[t for t in a.delete_tables.split(",") if t],
                  persist=a.persist)
    store.ensure_users(a.users.split(","))
    srv = make_server(a.host, a.port, user=a.user, password=a.password, store=store,
                      tls=(a.cert, a.key) if a.tls else None)
    print(f"mock servicenow on {'https' if a.tls else 'http'}://{a.host}:{srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
