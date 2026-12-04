"""Browser pages for the mock ServiceNow: a login page, the incident list and the incident form.

Enough of the classic UI for a demo: an operator logs in with the mock's user, sees the incidents
FortiSOAR or FortiSOC opened, and opens one to read its fields, resolution and work notes. Pages
are read-only; changes go through the Table API like a real instance.
"""
from __future__ import annotations

from html import escape
from urllib.parse import quote

STATES = {"1": "New", "2": "In Progress", "3": "On Hold", "6": "Resolved", "7": "Closed", "8": "Canceled"}
PRIORITIES = {"1": "1 - Critical", "2": "2 - High", "3": "3 - Moderate", "4": "4 - Low", "5": "5 - Planning"}
LEVELS = {"1": "1 - High", "2": "2 - Medium", "3": "3 - Low"}
PRIORITY_DOT = {"1": "#d0021b", "2": "#f5a623", "3": "#f8e71c", "4": "#7ed321", "5": "#9b9b9b"}

CSS = """
*{box-sizing:border-box}body{margin:0;font:14px/1.45 "Source Sans Pro","Segoe UI",Helvetica,Arial,sans-serif;color:#2e2e2e;background:#f4f5f5}
a{color:#1f6fb5;text-decoration:none}a:hover{text-decoration:underline}
.top{height:48px;background:#293e40;color:#fff;display:flex;align-items:center;padding:0 16px;gap:18px}
.brand{font-weight:700;font-size:20px;letter-spacing:-.3px}.brand span{color:#81b5a1}
.tag{font-size:11px;border:1px solid #81b5a1;color:#c9e3d8;border-radius:10px;padding:1px 8px}
.top .sp{flex:1}.top a{color:#fff}.user{font-size:13px;opacity:.9}
.nav{width:220px;background:#303a46;color:#d9dde2;position:fixed;top:48px;bottom:0;padding:12px 0}
.nav h4{margin:10px 16px 4px;font-size:12px;text-transform:uppercase;color:#8e9aa7;letter-spacing:.5px}
.nav a{display:block;padding:6px 24px;color:#d9dde2;font-size:13px}.nav a.on,.nav a:hover{background:#3d4a59;text-decoration:none}
.main{margin-left:220px;padding:0}
.bar{background:#fff;border-bottom:1px solid #d6d9dc;padding:10px 16px;display:flex;align-items:center;gap:12px}
.bar h1{font-size:17px;margin:0;font-weight:600}.bar .sp{flex:1}
.bar input{border:1px solid #bdc3c7;border-radius:3px;padding:5px 8px;width:240px}
.btn{background:#fff;border:1px solid #bdc3c7;border-radius:3px;padding:5px 12px;color:#2e2e2e;cursor:pointer;font-size:13px}
.btn.pri{background:#278efc;border-color:#278efc;color:#fff}
.crumb{font-size:12px;color:#6b7680;padding:6px 16px;background:#fff;border-bottom:1px solid #e5e7e9}
table.list{width:100%;border-collapse:collapse;background:#fff}
.list th{text-align:left;font-weight:600;font-size:13px;padding:7px 10px;border-bottom:2px solid #d6d9dc;background:#f9fafa;white-space:nowrap}
.list td{padding:6px 10px;border-bottom:1px solid #eceeef;font-size:13px;vertical-align:top}
.list tr:hover td{background:#f2f8fd}.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
.empty{padding:30px;text-align:center;color:#6b7680;background:#fff}
.form{background:#fff;margin:12px 16px;border:1px solid #d6d9dc;border-radius:3px;padding:16px 20px}
.grid{display:grid;grid-template-columns:1fr 1fr;column-gap:48px}
.f{display:grid;grid-template-columns:150px 1fr;align-items:center;margin:5px 0}
.f label{text-align:right;padding-right:12px;color:#4a545c;font-size:13px}
.f .v{border:1px solid #cfd4d8;border-radius:3px;padding:5px 8px;min-height:30px;background:#fafbfb;font-size:13px;white-space:pre-wrap;word-break:break-word}
.wide .f{grid-template-columns:150px 1fr}
.sec{font-weight:600;margin:18px 0 6px;padding-bottom:4px;border-bottom:1px solid #e5e7e9}
.j{border-left:3px solid #81b5a1;background:#fafbfb;margin:8px 0;padding:8px 12px}
.j.c{border-left-color:#278efc}.j .h{font-size:12px;color:#6b7680;margin-bottom:3px}.j .b{white-space:pre-wrap}
.login{min-height:100vh;display:flex;align-items:center;justify-content:center;background:#293e40}
.card{background:#fff;width:380px;border-radius:6px;padding:34px 36px;box-shadow:0 8px 30px rgba(0,0,0,.35)}
.card .brand{color:#293e40;font-size:28px;text-align:center;margin-bottom:6px}
.card .sub{text-align:center;color:#6b7680;font-size:13px;margin-bottom:22px}
.card label{display:block;font-size:13px;margin:12px 0 4px;color:#4a545c}
.card input{width:100%;padding:9px 10px;border:1px solid #bdc3c7;border-radius:3px;font-size:14px}
.card button{width:100%;margin-top:22px;padding:10px;background:#293e40;color:#fff;border:0;border-radius:3px;font-size:15px;cursor:pointer}
.card .err{background:#fdecea;color:#a51c1c;border-radius:3px;padding:8px 10px;font-size:13px;margin-bottom:6px}
.card .foot{text-align:center;font-size:12px;color:#8e9aa7;margin-top:18px}
"""


def _page(title: str, body: str) -> str:
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{escape(title)}</title>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'><style>{CSS}</style></head>"
            f"<body>{body}</body></html>")


def login_page(error: str = "", next_url: str = "") -> str:
    err = f"<div class='err'>{escape(error)}</div>" if error else ""
    return _page("Log in | ServiceNow", f"""
<div class='login'><form class='card' method='post' action='/login.do'>
 <div class='brand'>service<span>now</span></div><div class='sub'>Lab instance</div>{err}
 <input type='hidden' name='next' value='{escape(next_url, quote=True)}'>
 <label for='user_name'>User name</label><input id='user_name' name='user_name' autocomplete='username' autofocus>
 <label for='user_password'>Password</label><input id='user_password' name='user_password' type='password' autocomplete='current-password'>
 <button type='submit'>Log in</button>
 <div class='foot'>Mock ServiceNow for demos and tests</div>
</form></div>""")


def _ref(store, value, table: str = "sys_user") -> str:
    """A reference field's display value: a sys_id, a {value, display_value} dict or plain text."""
    if isinstance(value, dict):
        value = value.get("display_value") or value.get("value") or ""
    value = str(value or "")
    rec = store.tables.get(table, {}).get(value)
    if rec:
        return str(rec.get("name") or rec.get("user_name") or value)
    return value


def _shell(user: str, active: str, title: str, inner: str) -> str:
    nav = "".join(f"<a href='{h}' class='{'on' if k == active else ''}'>{t}</a>" for k, h, t in (
        ("open", "/incident_list.do?sysparm_query=active%3Dtrue", "Open"),
        ("all", "/incident_list.do", "All"),
        ("resolved", "/incident_list.do?sysparm_query=active%3Dfalse", "Resolved / Closed"),
    ))
    return _page(title, f"""
<div class='top'><div class='brand'>service<span>now</span></div><span class='tag'>Lab instance</span>
 <div class='sp'></div><span class='user'>{escape(user)}</span><a href='/logout.do'>Log out</a></div>
<div class='nav'><h4>Incident</h4>{nav}</div><div class='main'>{inner}</div>""")


def incident_list(store, user: str, query: str = "", search: str = "") -> str:
    rows = list(store.tables.get("incident", {}).values())
    active = "all"
    if query == "active=true":
        rows, active = [r for r in rows if str(r.get("active")) == "true"], "open"
    elif query == "active=false":
        rows, active = [r for r in rows if str(r.get("active")) != "true"], "resolved"
    if search:
        s = search.lower()
        rows = [r for r in rows if s in str(r.get("number", "")).lower() or s in str(r.get("short_description", "")).lower()]
    rows.sort(key=lambda r: str(r.get("sys_created_on", "")), reverse=True)
    if rows:
        body = "".join(f"""<tr onclick="location='/incident.do?sys_id={quote(str(r.get('sys_id', '')))}'" style="cursor:pointer">
 <td><a href='/incident.do?sys_id={quote(str(r.get('sys_id', '')))}'>{escape(str(r.get('number', '')))}</a></td>
 <td>{escape(str(r.get('opened_at') or r.get('sys_created_on') or ''))}</td>
 <td>{escape(str(r.get('short_description', '')))}</td>
 <td>{escape(_ref(store, r.get('caller_id')))}</td>
 <td><span class='dot' style='background:{PRIORITY_DOT.get(str(r.get('priority')), '#9b9b9b')}'></span>{escape(PRIORITIES.get(str(r.get('priority')), str(r.get('priority', ''))))}</td>
 <td>{escape(STATES.get(str(r.get('state')), str(r.get('state', ''))))}</td>
 <td>{escape(str(r.get('category', '')))}</td>
 <td>{escape(_ref(store, r.get('assignment_group'), 'sys_user_group'))}</td>
 <td>{escape(_ref(store, r.get('assigned_to')))}</td>
 <td>{escape(str(r.get('sys_updated_on', '')))}</td></tr>""" for r in rows)
        table = ("<table class='list'><tr><th>Number</th><th>Opened</th><th>Short description</th><th>Caller</th>"
                 "<th>Priority</th><th>State</th><th>Category</th><th>Assignment group</th><th>Assigned to</th>"
                 f"<th>Updated</th></tr>{body}</table>")
    else:
        table = "<div class='empty'>No records to display</div>"
    q = escape(query, quote=True)
    inner = f"""<div class='bar'><h1>Incidents</h1><span>{len(rows)} records</span><div class='sp'></div>
 <form method='get' action='/incident_list.do'><input type='hidden' name='sysparm_query' value='{q}'>
 <input name='sysparm_search' placeholder='Search number or short description' value='{escape(search, quote=True)}'></form>
 <a class='btn' href='/incident_list.do?{('sysparm_query=' + quote(query)) if query else ''}'>Refresh</a></div>
<div class='crumb'>All &gt; Incidents{(' &gt; ' + escape(query)) if query else ''}</div>{table}"""
    return _shell(user, active, "Incidents | ServiceNow", inner)


def _f(label: str, value) -> str:
    return f"<div class='f'><label>{escape(label)}</label><div class='v'>{escape(str(value or ''))}</div></div>"


def incident_form(store, user: str, sys_id: str) -> str | None:
    r = store.tables.get("incident", {}).get(sys_id)
    if r is None:
        return None
    g = lambda k: str(r.get(k) or "")  # noqa: E731
    left = "".join((_f("Number", g("number")), _f("Caller", _ref(store, r.get("caller_id"))),
                    _f("Category", g("category")), _f("Subcategory", g("subcategory")),
                    _f("Service", _ref(store, r.get("business_service"), "cmdb_ci_service")),
                    _f("Configuration item", _ref(store, r.get("cmdb_ci"), "cmdb_ci")),
                    _f("Contact type", g("contact_type"))))
    right = "".join((_f("Opened", g("opened_at") or g("sys_created_on")),
                     _f("State", STATES.get(g("state"), g("state"))),
                     _f("Impact", LEVELS.get(g("impact"), g("impact"))),
                     _f("Urgency", LEVELS.get(g("urgency"), g("urgency"))),
                     _f("Priority", PRIORITIES.get(g("priority"), g("priority"))),
                     _f("Assignment group", _ref(store, r.get("assignment_group"), "sys_user_group")),
                     _f("Assigned to", _ref(store, r.get("assigned_to")))))
    entries = store.journal.get(sys_id, []) if hasattr(store, "journal") else []
    if not entries:  # a record from before the journal existed: show the last values
        entries = [{"field": k, "value": g(k), "at": g("sys_updated_on")} for k in ("work_notes", "comments") if g(k)]
    notes = "".join(
        f"<div class='j{' c' if e['field'] == 'comments' else ''}'><div class='h'>"
        f"{'Additional comments' if e['field'] == 'comments' else 'Work notes'} &bull; {escape(str(e.get('at', '')))}</div>"
        f"<div class='b'>{escape(str(e.get('value', '')))}</div></div>" for e in reversed(entries)
    ) or "<div style='color:#6b7680;font-size:13px'>No activity</div>"
    resolution = "".join((_f("Resolution code", g("close_code")), _f("Resolution notes", g("close_notes")),
                          _f("Resolved", g("resolved_at") or g("closed_at"))))
    inner = f"""<div class='bar'><a class='btn' href='/incident_list.do'>&lsaquo; Back</a>
 <h1>Incident &nbsp;{escape(g('number'))}</h1><div class='sp'></div>
 <span>{escape(STATES.get(g('state'), g('state')))}</span></div>
<div class='crumb'>Incidents &gt; {escape(g('number'))}</div>
<div class='form'><div class='grid'><div>{left}</div><div>{right}</div></div>
 <div class='wide'>{_f('Short description', g('short_description'))}{_f('Description', g('description'))}</div>
 <div class='sec'>Resolution information</div><div class='grid'><div>{resolution}</div><div></div></div>
 <div class='sec'>Activity</div>{notes}</div>"""
    return _shell(user, "all", f"{g('number')} | Incident | ServiceNow", inner)
