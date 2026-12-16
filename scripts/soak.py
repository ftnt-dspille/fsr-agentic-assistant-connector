#!/usr/bin/env python3
"""Compressed unattended soak (roadmap S2): a week of normal volume in ~24 hours.

The stable box takes alerts from three kinds of source: a SIEM, an EDR and a
ticket system. This driver plants per-run-token events into those SOURCES (it
never writes to the box under test) at a multiple of the measured normal rate,
mixes benign noise in, and later reads the box over REST to say which planted
token produced a case and which did not. A planted token that never produced a
case is a MISS.

    soak.py start    --state <file> --plant-env <box .env> --watch-env <box .env> [--hours 24]
    soak.py tick     --state <file>            (run from launchd or cron; idempotent)
    soak.py preflight --state <file>           (is every source's ingestion path alive?)
    soak.py report   --state <file> [--json]

Volume: `--week-triaged` (read from `make daily-counts BOX=<alias> DAYS=7`) spread
over `--hours`: a week's count in one day is a 7x rate. Mix: SIEM, EDR and ticket
events by `SHARES`; `NOISE_SHARE` of them benign (the distractor items of the
S1 scenarios). Planting goes through the S1 planter code (planter_sources), so a
plant the generator cannot raise fails here, not silently.

The plant box carries the generator connectors (an ssh configuration per source
host); the watch box is the one under test. They may be different boxes.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import box_patience as BP  # noqa: E402
import daily_counts as dc  # noqa: E402

SHARES = {"siem": 0.45, "edr": 0.12, "snow": 0.43}
# A planted needle should come back as one of these dispositions; noise as the others.
NEEDLE_VERDICTS = frozenset({"true_positive", "suspicious"})
NOISE_VERDICTS = frozenset({"benign", "false_positive"})
NOISE_SHARE = 0.35
MAX_ATTEMPTS = 3
MAX_PER_TICK = 6
# Auto-triage takes only High and Critical alerts, and a planted SIEM incident
# is raised by a rule that files it Medium. So each planted SIEM incident is
# raised to this severity once it is readable (see `settle`): the soak then
# exercises auto-triage on its own plants without lowering the box's threshold.
SIEM_SEVERITY = "HIGH"
SETTLE_AFTER_S = 45
SETTLE_GIVE_UP_S = 3 * 3600
SNOW_SCENARIOS = ("snow_exfil_ubuntu", "snow_phish_credharvest", "snow_malware_trojan",
                  "snow_ransomware_precursor", "snow_lateral_movement", "snow_bruteforce_spray",
                  "snow_insider_data_access", "snow_powershell_exec")
# Public resolver addresses, none in the S1 pool and none used by the lab's own
# EDR timer. FortiEDR makes a new event only for a never-seen destination, so
# each EDR plant spends one.
EDR_POOL = (
    "1.1.1.2", "1.0.0.2", "1.1.1.3", "1.0.0.3", "9.9.9.10", "149.112.112.10", "9.9.9.11",
    "149.112.112.11", "208.67.222.123", "208.67.220.123", "208.67.222.2", "208.67.220.2",
    "76.76.2.0", "76.76.10.0", "94.140.14.15", "94.140.15.16", "185.228.168.10",
    "185.228.169.11", "8.26.56.26", "8.20.247.20", "64.6.64.6", "64.6.65.6", "84.200.69.80",
    "84.200.70.40", "77.88.8.8", "77.88.8.1", "156.154.70.1", "156.154.71.1", "45.90.28.0",
    "45.90.30.0", "91.239.100.100", "89.233.43.71", "80.80.80.80", "80.80.81.81",
)
# The ingestion path each source needs on the box under test: a schedule whose
# name carries the key, enabled, pointing at an ACTIVE playbook.
INGEST_KEYS = {"siem": "fortisiem", "edr": "fortiedr", "snow": "servicenow"}


# ------------------------------------------------------------------ the plan --
def _split(total: int, shares: dict[str, float]) -> dict[str, int]:
    """Largest-remainder split of `total` by `shares`: counts sum to total."""
    raw = {k: total * v / sum(shares.values()) for k, v in shares.items()}
    out = {k: int(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: raw[k] - out[k], reverse=True)[: total - sum(out.values())]:
        out[k] += 1
    return out


def plan_total(week_triaged: int, hours: float, days: int = 7, scale: float | None = None) -> int:
    """Events to plant: the measured normal per-day volume times `scale` (default
    the number of days measured, so a week's volume), over `hours`."""
    scale = days if scale is None else scale
    return max(1, round(week_triaged / days * scale * hours / 24.0))


def build_plan(*, week_triaged: int, hours: float, start: float, days: int = 7,
               scale: float | None = None, seed: int = 7,
               snow_items: dict[str, list[tuple[str, str]]] | None = None) -> list[dict]:
    """The events to plant, sorted by due time. `snow_items` maps a ticket
    scenario to its (label, role) items; without it ticket events name a
    generic needle/distractor."""
    rng = random.Random(seed)
    total = plan_total(week_triaged, hours, days, scale)
    counts = _split(total, SHARES)
    events: list[dict] = []
    for source, n in counts.items():
        for i in range(n):
            due = start + (i + rng.uniform(0.1, 0.9)) / n * hours * 3600
            noise = source != "edr" and rng.random() < NOISE_SHARE
            ev = {"source": source, "due": round(due, 1), "role": "noise" if noise else "needle",
                  "status": "pending", "attempts": 0}
            if source == "siem":
                ev["scenario"] = "siem_incident_needle"
                ev["label"] = rng.choice(("distractor_similar", "distractor_other_host")) if noise else "needle"
            elif source == "edr":
                ev["scenario"], ev["label"] = "edr_event_needle", "needle"
            else:
                sc = SNOW_SCENARIOS[len(events) % len(SNOW_SCENARIOS)] if not snow_items else \
                    sorted(snow_items)[len(events) % len(snow_items)]
                ev["scenario"] = sc
                want = "distractor" if noise else "needle"
                labels = [l for l, r in (snow_items or {}).get(sc, []) if r == want] or [
                    "needle" if not noise else "distractor_similar"]
                ev["label"] = rng.choice(labels)
            events.append(ev)
    events.sort(key=lambda e: e["due"])
    for n, ev in enumerate(events):
        ev["id"] = f"e{n:03d}"
    return events


def due_events(events: list[dict], now: float, limit: int = MAX_PER_TICK) -> list[dict]:
    """Events to plant now: pending, or failed with attempts left, whose time has
    come. Earliest first, at most `limit` (a late job catches up over ticks)."""
    ready = [e for e in events if e["due"] <= now and
             (e["status"] == "pending" or (e["status"] == "failed" and e["attempts"] < MAX_ATTEMPTS))]
    return sorted(ready, key=lambda e: e["due"])[:limit]


# -------------------------------------------------------------- state + lock --
def load(path: str | Path) -> dict:
    return json.loads(Path(path).read_text())


def save(state: dict, path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, p)


@contextlib.contextmanager
def locked(path: str | Path):
    """One tick at a time: a second job exits instead of double-planting."""
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


# ------------------------------------------------------------------ planting --
def trimmed(scenario: dict, label: str) -> dict:
    """The scenario with only the named item, so one event plants one record."""
    items = [i for i in scenario["items"] if i["label"] == label]
    if not items:
        raise KeyError(f"{scenario['name']}: no item {label!r}")
    return {**scenario, "items": items}


def plant_event(ev: dict, *, load_scenario: Callable[[str], dict], clients: dict[str, Any],
                configs: dict[str, str], env: dict, state: dict, used_path: str) -> dict:
    """Plant ONE event through the S1 planter. Returns the planted entry; the
    token (an EDR event's destination) lands on the event."""
    import planter
    import planter_sources as PS
    sc = trimmed(load_scenario(ev["scenario"]), ev["label"])
    cfg = configs.get(sc["source"], "")
    sub = {"items": []}
    if sc["source"] == "servicenow":
        made = planter.plant(clients["servicenow"], sc, cfg, sub)
    else:
        if sc["source"] == "fortiedr":
            sc = {**sc, "generator": {**sc["generator"], "destinations": list(EDR_POOL)}}
        made = PS.plant(clients[sc["source"]], sc, cfg, sub, env=env, token_fn=planter.new_token,
                        used_path=used_path)
    ent = made[0]
    ev.update(token=ent["token"], planted_at=time.time(), ref=ent.get("number") or ent.get("destination") or "")
    return ent


def tick(state: dict, path: str | Path, now: float, plant: Callable[[dict], Any]) -> dict:
    """Plant what is due. A failure is recorded on the event (with its message)
    and retried on a later tick, never lost or double-planted: an event is saved
    `planted` the moment the plant returns."""
    out = {"planted": 0, "failed": 0, "due": 0}
    for ev in due_events(state["events"], now):
        out["due"] += 1
        ev["attempts"] += 1
        try:
            plant(ev)
            ev["status"], ev["error"] = "planted", None
            out["planted"] += 1
        except Exception as ex:  # noqa: BLE001 -- recorded, retried, reported
            ev["status"], ev["error"] = "failed", f"{type(ex).__name__}: {str(ex)[:200]}"
            out["failed"] += 1
        save(state, path)
    return out


def settle_due(events: list[dict], now: float) -> list[dict]:
    """Planted SIEM events whose incident has not yet been raised to
    SIEM_SEVERITY: planted at least SETTLE_AFTER_S ago (correlation takes a
    moment), not older than SETTLE_GIVE_UP_S."""
    return [e for e in events if e["source"] == "siem" and e["status"] == "planted"
            and not e.get("severity_set") and e.get("planted_at")
            and SETTLE_AFTER_S <= now - e["planted_at"] <= SETTLE_GIVE_UP_S]


def settle(state: dict, path: str | Path, now: float, raise_severity: Callable[[dict], bool]) -> dict:
    """Raise each readable planted SIEM incident to SIEM_SEVERITY. `raise_severity`
    returns True once done, False while the incident is not readable yet, and
    may raise (recorded on the event, retried next tick)."""
    out = {"raised": 0, "waiting": 0, "failed": 0}
    for ev in settle_due(state["events"], now):
        try:
            done = raise_severity(ev)
        except Exception as ex:  # noqa: BLE001 -- recorded, retried
            ev["severity_error"] = f"{type(ex).__name__}: {str(ex)[:200]}"
            out["failed"] += 1
            save(state, path)
            continue
        if done:
            ev["severity_set"], ev["severity_error"] = SIEM_SEVERITY, None
            out["raised"] += 1
            save(state, path)
        else:
            out["waiting"] += 1
    return out


def raise_siem_severity(ev: dict, *, load_scenario: Callable[[str], dict], client: Any,
                        config: str) -> bool:
    """Find the planted incident through the connector and set its severity."""
    import planter_sources as PS
    sc = trimmed(load_scenario(ev["scenario"]), ev["label"])
    item = sc["items"][0]
    entry = {"config": config, "host": item.get("host", ""), "token": ev["token"]}
    ids = PS.find(client, sc, entry)
    if not ids:
        return False
    for iid in ids:
        res = client.connectors.execute(sc["connector"], "update_incident_severity", config=config,
                                        params={"incident_id": iid, "severity": SIEM_SEVERITY})
        if not getattr(res, "ok", False):
            raise RuntimeError(f"update_incident_severity {iid}: {str(getattr(res, 'message', res))[:150]}")
    return True


# ----------------------------------------------------------------- detection --
def ingestion_gaps(schedules: list[dict], wf_active: Callable[[str], Optional[bool]],
                   sources: tuple[str, ...] = tuple(INGEST_KEYS)) -> list[dict]:
    """Sources whose events can never become alerts on the box: no enabled
    schedule carries the source's key, or the playbook it fires is inactive (a
    schedule that fires an inactive playbook looks alive and creates nothing)."""
    gaps = []
    for src in sources:
        key = INGEST_KEYS[src]
        rows = [r for r in schedules if key in (r.get("name") or "").lower() and r.get("enabled")]
        if not rows:
            gaps.append({"source": src, "why": f"no enabled ingestion schedule names {key!r}"})
            continue
        live = [r for r in rows if wf_active((r.get("kwargs") or {}).get("wf_iri", "")) is True]
        if not live:
            gaps.append({"source": src, "why": f"every {key!r} schedule fires an inactive or missing playbook"})
    return gaps


def _like(field: str, value: str) -> dict:
    return {"field": field, "operator": "like", "value": f"%{value}%"}


def find_alerts(client: Any, token: str) -> list[dict]:
    """Alerts on the box whose name or description carries `token`."""
    q = {"logic": "OR", "filters": [_like("name", token), _like("description", token)]}
    d = client.post("/api/query/alerts?$limit=25", q)
    d = d if isinstance(d, dict) else d.json()
    # `like %1.0.0.2%` also matches 11.0.0.29 or a CVE title; keep only alerts
    # that carry the token as a whole word (an address does not end in a digit).
    pat = re.compile(rf"(?<![\w.]){re.escape(token)}(?![\w]|\.\d)")
    return [a for a in d.get("hydra:member", [])
            if pat.search(f"{a.get('name') or ''} {a.get('description') or ''}")]


def locate(ev: dict, alerts_for: Callable[[str], list[dict]], hunt_text: str,
           auto_sessions: set[str]) -> dict:
    """Where an event produced a case: an alert carrying its token, or (an EDR
    event, which the box reads rather than ingests) a hunt summary naming its
    destination. `triaged` = an auto-triage session exists for that alert."""
    tok = ev.get("token") or ""
    if not tok:
        return {"case": None, "via": None, "triaged": False}
    hits = alerts_for(tok)
    if hits:
        uid = hits[0].get("uuid") or str(hits[0].get("@id", "")).rsplit("/", 1)[-1]
        return {"case": uid, "via": "alert", "triaged": f"auto:alerts:{uid}" in auto_sessions}
    if ev["source"] == "edr" and re.search(rf"(?<![\d.]){re.escape(tok)}(?![\d])", hunt_text):
        return {"case": "hunt", "via": "hunt", "triaged": True}
    return {"case": None, "via": None, "triaged": False}


def misses(events: list[dict], located: dict[str, dict]) -> list[dict]:
    """Planted events with no case. A benign noise event may legitimately be
    ignored by auto-triage, but it must still have produced the alert."""
    return [e for e in events if e["status"] == "planted" and not located.get(e["id"], {}).get("case")]


def verdict_of(op: Callable[[str, dict], dict], uid: str) -> Optional[str]:
    """The disposition of the auto-triage verdict card on alert `uid`, or None when the
    session stored no verdict card (no turn, or a turn that ended without one)."""
    from fsr_playbooks.harness.frames import frames_of
    h = op("chat_history", {"session_id": f"auto:alerts:{uid}"})
    cards = [f for t in h.get("turns") or [] for f in frames_of(t, "verdict_card")]
    return (cards[-1].get("disposition") or None) if cards else None


def score_verdicts(events: list[dict], located: dict[str, dict],
                   verdict_for: Callable[[str], Optional[str]]) -> dict:
    """Each triaged planted case scored against its planted role, per source leg. A needle
    should come back true_positive or suspicious; noise should come back benign or
    false_positive. A case with no stored verdict is `no_verdict`, not a guess. An EDR event
    is read from a hunt summary, which carries no verdict card, so it is `not_scored`."""
    out: dict[str, dict] = {}
    for e in events:
        if e["status"] != "planted":
            continue
        leg = out.setdefault(e["source"], {"planted": 0, "scored": 0, "correct": 0, "wrong": 0,
                                           "no_verdict": 0, "not_scored": 0, "wrong_cases": []})
        leg["planted"] += 1
        loc = located.get(e["id"], {})
        if not loc.get("case") or loc.get("via") != "alert" or not loc.get("triaged"):
            leg["not_scored"] += 1
            continue
        leg["scored"] += 1
        disp = verdict_for(loc["case"])
        expected = NEEDLE_VERDICTS if e.get("role") == "needle" else NOISE_VERDICTS
        if disp is None:
            leg["no_verdict"] += 1
        elif disp in expected:
            leg["correct"] += 1
        else:
            leg["wrong"] += 1
            leg["wrong_cases"].append({"id": e["id"], "role": e.get("role"), "verdict": disp, "case": loc["case"]})
    for leg in out.values():
        leg["accuracy"] = round(leg["correct"] / leg["scored"], 3) if leg["scored"] else None
    return out


# -------------------------------------------------------------------- report --
def window_counts(op: Callable[[str, dict], dict], start: float, end: float, step: float = 3600.0) -> list[dict]:
    """One shift_summary row per `step` window, same columns as daily-counts."""
    rows, t = [], start
    while t < end:
        until = min(t + step, end)
        res = op("shift_summary", {"hours": (until - t) / 3600.0, "until": until})
        if not isinstance(res, dict) or not res.get("ok"):
            raise RuntimeError(f"shift_summary failed for {time.strftime('%H:%M', time.gmtime(t))}")
        row = dc._row(t, res)
        row["day"] = time.strftime("%m-%d %H:00", time.gmtime(t))
        rows.append(row)
        t += step
    return rows


def failed_triage(audit: dict, since: float) -> list[dict]:
    """Auto-triage and hunt turns that ended in an error."""
    auto = {s["session_id"] for s in audit.get("sessions", [])
            if s["session_id"].startswith(("auto:", "hunt:"))}
    out = []
    for t in audit.get("turns", []):
        if t.get("error") and t.get("session_id") in auto:
            out.append({"session": t["session_id"], "at": t.get("at"), "error": str(t["error"])[:160]})
    return out


def summarize(state: dict, located: dict[str, dict]) -> dict:
    evs = state["events"]
    by = {}
    for e in evs:
        b = by.setdefault(e["source"], {"planned": 0, "planted": 0, "failed": 0, "pending": 0,
                                        "case": 0, "triaged": 0, "missed": 0})
        b["planned"] += 1
        b[e["status"] if e["status"] in ("planted", "failed", "pending") else "pending"] += 1
        loc = located.get(e["id"], {})
        if e["status"] == "planted":
            if loc.get("case"):
                b["case"] += 1
                b["triaged"] += 1 if loc.get("triaged") else 0
            else:
                b["missed"] += 1
    return by


def render_table(rows: list[dict]) -> str:
    cols = ("day", "triaged", "handled", "escalated", "errors", "hunts", "findings")
    body = rows + [{"day": "total", **{c: sum(r[c] for r in rows) for c in cols[1:]}}]
    w = {c: max(len(c), *(len(str(r[c])) for r in body)) for c in cols}
    line = lambda r: "  ".join(str(r[c]).ljust(w[c]) if c == "day" else str(r[c]).rjust(w[c]) for c in cols)  # noqa: E731
    return "\n".join([line({c: c for c in cols}), "-" * (sum(w.values()) + 2 * len(cols)), *map(line, body)])


# ----------------------------------------------------------------------- CLI --
def _client(env: str):
    from pyfsr import FortiSOAR
    # One per-call timeout for every box call (box_policy.json): a call that runs past it is
    # retried under the policy deadline, not failed outright.
    return FortiSOAR.from_env_file(env, timeout=BP.CALL_TIMEOUT_S)


@contextlib.contextmanager
def _timeout_for(client: Any, seconds: float):
    """Set the client's per-request timeout for one call, then restore it."""
    prev = getattr(client, "timeout", None)
    client.timeout = seconds
    try:
        yield
    finally:
        client.timeout = prev


def _patient(op: Callable[[str, dict], dict], slow: list[str], sleep: Callable[[float], None] = time.sleep) -> Callable[[str, dict], dict]:
    """`op` under the shared box patience policy: a transient failure (timeout, gateway
    502/503/504) is retried with backoff until the policy deadline. A call that needed retries
    is recorded in `slow` (reported as a WARN, not a failure)."""
    def patient(name: str, params: dict) -> dict:
        p = BP.retry_until(lambda: op(name, params), what=f"soak report: {name}", sleep=sleep)
        if p.slow:
            slow.append(f"{name}: {p.warn_detail()}")
        return p.value
    return patient


def _op(client: Any, config: Optional[str] = None):
    from session_analyze import CONNECTOR  # noqa: F401
    def op(name: str, params: dict) -> dict:
        # The operation's own budget (box_policy.json call_timeout_overrides), else the policy default.
        with _timeout_for(client, BP.timeout_for(name)):
            res = client.connectors.execute(CONNECTOR, name, config=config, params=params)
        return res.data if isinstance(res.data, dict) else {}
    return op


def _schedules(client: Any) -> list[dict]:
    d = client.get("/api/wf/api/scheduled/?format=json&limit=2147483647")
    d = d if isinstance(d, (dict, list)) else d.json()
    return d if isinstance(d, list) else (d.get("hydra:member") or d.get("results") or [])


def _wf_active_fn(client: Any):
    def active(iri: str) -> Optional[bool]:
        if not iri:
            return None
        try:
            d = client.get(iri)
            d = d if isinstance(d, dict) else d.json()
            return bool(d.get("isActive"))
        except Exception:  # noqa: BLE001
            return None
    return active


def cmd_start(a) -> int:
    import planter
    week = a.week_triaged
    start = time.time() if a.start is None else a.start
    plan_items = {}
    for n in SNOW_SCENARIOS:
        sc = planter.load_scenario(n)
        plan_items[n] = [(i["label"], i["role"]) for i in sc["items"]]
    events = build_plan(week_triaged=week, hours=a.hours, start=start, days=a.days, snow_items=plan_items)
    state = {"started": start, "hours": a.hours, "week_triaged": week, "days_measured": a.days,
             "plant_env": a.plant_env, "watch_env": a.watch_env, "events": events,
             "configs": dict(c.split("=", 1) for c in a.config)}
    save(state, a.state)
    n = len(events)
    print(f"soak planned: {n} events over {a.hours}h from {time.strftime('%Y-%m-%d %H:%M', time.gmtime(start))} UTC "
          f"({', '.join(f'{k} {v}' for k, v in sorted(_split(n, SHARES).items()))})")
    return 0


def cmd_tick(a) -> int:
    import planter
    with locked(a.state) as got:
        if not got:
            print("soak tick: another tick is running")
            return 0
        state = load(a.state)
        clients: dict[str, Any] = {}
        env = dict(os.environ)

        def plant(ev: dict):
            if not clients:
                plant_c = _client(state["plant_env"])
                watch_c = _client(state["watch_env"])
                clients.update(servicenow=watch_c, fortisiem=plant_c, fortiedr=plant_c)
            return plant_event(ev, load_scenario=planter.load_scenario, clients=clients,
                               configs=state["configs"], env=env, state=state,
                               used_path=str(Path(a.state).with_name("edr_used.json")))
        res = tick(state, a.state, time.time(), plant)
        sres = settle(state, a.state, time.time(), lambda ev: raise_siem_severity(
            ev, load_scenario=planter.load_scenario, client=_client(state["plant_env"]),
            config=state["configs"]["fortisiem"]))
        left = sum(1 for e in state["events"] if e["status"] == "pending")
        print(f"soak tick: planted {res['planted']}, failed {res['failed']}, pending {left}; "
              f"siem severity raised {sres['raised']}, waiting {sres['waiting']}, failed {sres['failed']}")
        return 0


def cmd_preflight(a) -> int:
    state = load(a.state)
    c = _client(state["watch_env"])
    gaps = ingestion_gaps(_schedules(c), _wf_active_fn(c))
    for g in gaps:
        print(f"GAP {g['source']}: {g['why']}")
    print("preflight: " + ("ingestion paths alive for every source" if not gaps else f"{len(gaps)} source(s) cannot reach the box as alerts"))
    return 1 if gaps else 0


def cmd_report(a) -> int:
    state = load(a.state)
    c = _client(state["watch_env"])
    slow: list[str] = []
    op = _patient(_op(c), slow)
    now = time.time()
    start = state["started"]
    end = min(now, start + state["hours"] * 3600 + 3600)
    hunts = op("list_hunts", {}).get("hunts", [])
    hunt_text = " ".join(r.get("summary") or "" for h in hunts for r in h.get("runs", []))
    audit_res = op("export_audit", {"hours": (end - start) / 3600.0 + 1, "until": end, "format": "json"})
    audit = json.loads(audit_res.get("json") or "{}")
    autos = {s["session_id"] for s in audit.get("sessions", [])}
    located = {e["id"]: locate(e, lambda t: BP.retry_until(lambda: find_alerts(c, t), what="soak report: alerts").value,
                               hunt_text, autos)
               for e in state["events"] if e["status"] == "planted"}
    verdict_memo: dict[str, Optional[str]] = {}

    def verdict_for(uid: str) -> Optional[str]:
        if uid not in verdict_memo:
            verdict_memo[uid] = verdict_of(op, uid)
        return verdict_memo[uid]
    verdicts = score_verdicts(state["events"], located, verdict_for)
    hourly = window_counts(op, start, end)
    daily = dc.daily_counts(op, start, end)
    fails = failed_triage(audit, start)
    miss = misses(state["events"], located)
    gaps = ingestion_gaps(_schedules(c), _wf_active_fn(c))
    summary = summarize(state, located)
    outdir = Path(a.state).with_suffix("")
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "audit.json").write_text(json.dumps(audit, indent=1))
    result = {"summary": summary, "verdicts": verdicts, "slow_calls": slow,
              "hourly": hourly, "daily": daily, "failed_triage": fails,
              "misses": [{k: m.get(k) for k in ("id", "source", "scenario", "label", "role", "token", "error")} for m in miss],
              "plant_failures": [{k: e.get(k) for k in ("id", "source", "error")} for e in state["events"] if e["status"] == "failed"],
              "ingestion_gaps": gaps, "audit_file": str(outdir / "audit.json")}
    if a.json:
        print(json.dumps(result, indent=1))
    else:
        print("== plants by source (planted, case produced, auto-triaged, missed) ==")
        for k, b in sorted(summary.items()):
            print(f"{k:5} planned {b['planned']:3} planted {b['planted']:3} failed {b['failed']:2} "
                  f"pending {b['pending']:3} case {b['case']:3} triaged {b['triaged']:3} missed {b['missed']:3}")
        print("\n== verdict accuracy (needle: true_positive|suspicious, noise: benign|false_positive) ==")
        for k, v in sorted(verdicts.items()):
            if not v["scored"]:
                print(f"{k:5} not scored ({v['not_scored']} planted without an alert case, e.g. EDR via hunt)")
                continue
            acc = f"{v['accuracy'] * 100:.1f}%"
            print(f"{k:5} scored {v['scored']:3} correct {v['correct']:3} wrong {v['wrong']:3} "
                  f"no verdict {v['no_verdict']:3} accuracy {acc}")
        for k, v in sorted(verdicts.items()):
            for w in v["wrong_cases"][:20]:
                print(f"  wrong {k} {w['id']} role={w['role']} verdict={w['verdict']} case={w['case']}")
        if slow:
            print(f"\n== slow but healthy box calls == {len(slow)}")
            for s_ in slow[:20]:
                print(f"  WARN {s_}")
        print("\n== per hour ==\n" + render_table(hourly))
        print("\n== per day ==\n" + render_table(daily))
        print(f"\n== audit export == {outdir / 'audit.json'} ({audit_res.get('counts')})")
        print(f"\n== failed triage runs == {len(fails)}")
        for f in fails[:20]:
            print(f"  {f['session']} {f['error']}")
        print(f"\n== ingestion gaps == {len(gaps)}")
        for g in gaps:
            print(f"  {g['source']}: {g['why']}")
        print(f"\n== missed tokens == {len(miss)}")
        for m in miss[:60]:
            print(f"  {m['id']} {m['source']} {m['scenario']}/{m['label']} {m.get('token')}")
    bad = bool(miss or fails or gaps or result["plant_failures"])
    return 1 if bad else 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--state", required=True)
    s.add_argument("--plant-env", required=True)
    s.add_argument("--watch-env", required=True)
    s.add_argument("--hours", type=float, default=24.0)
    s.add_argument("--week-triaged", type=int, required=True)
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--start", type=float)
    s.add_argument("--config", action="append", default=[], help="source=config name, e.g. fortisiem=NAME")
    for n in ("tick", "preflight", "report"):
        p = sub.add_parser(n)
        p.add_argument("--state", required=True)
        if n == "report":
            p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    return {"start": cmd_start, "tick": cmd_tick, "preflight": cmd_preflight, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
