#!/usr/bin/env python3
"""Install the promoted mains on a STABLE box through the FortiSOAR Import Wizard.

This is the body of `make stable BOX=<alias>` (the root Makefile runs the guard in
scripts/stable_guard.py first, then this). It never uses ssh, rsync or PyPI for the
box: one solution-pack zip goes up through the same import API the Import Wizard
drives (pyfsr `import_config.import_file`), and the appliance installs the bundled
connector and widget tarballs itself.

Built from the checkouts at their main HEAD, into <conn>/dist/stable/:
  framework   fsr_playbooks wheel built from packaging/fsr_playbooks (hatch-vcs: the
              version carries the commit, g<sha>); bundled inside the connector tgz
  connector   scripts/build.sh with FSR_PLAYBOOKS_WHEEL=<that wheel>: the platform's
              pip installs it from wheels/, so the box needs no PyPI for the framework
  widgets     agenticAssistant + agenticAssistantMonitor, packed fresh by the harness
              packager (never a cached tgz: a same-version rebuild would be skipped)
  pack        the Agentic Assistant solution pack (build_agentic_assistant_pack.py),
              validated by pyfsr's export checker before it is uploaded

Installs EXACTLY the repo's info.json versions. The importer's auto-bump is off (it
re-versions a box that already has the version on every run). Per artifact (connector,
each widget): a version not on the box is installed; the same version at the same head
as the install record is skipped (or resumed, when the record is "pending": see below); the same version at a different head is REFUSED with a
"make batch-ship bumps it" message; a newer version on the box is
refused. The record (dist/stable/installed-<box>.json) holds per-artifact version + head.

Crash safety: the record is written with status "pending" BEFORE the import and finalized
("installed") after verify. A run that dies after the import (transient box errors while
the integration workers restart are retried first, for up to RETRY_WINDOW seconds) leaves a
pending record; the next run sees the artifacts on the box matching it, skips the import
and finishes the default config, widget publish and verify. A same-version artifact with
no matching record is still refused.

Environment (set by the Makefile):
  BOX_ENV        the box's env file (pyfsr registry; resolved by scripts/box.sh)
  BOX            the alias (for the install record)
  MONOREPO       fsr_all_widgets main checkout     FRAMEWORK  fsr-playbook-framework checkout
  CONN_REPO      this repo's main checkout (the connector and pack builder)
  DIST_STABLE    output dir (default <conn>/dist/stable)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from functools import wraps
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import build_agentic_assistant_pack as pack  # noqa: E402  (the pack builder is the one assembler)
from pyfsr.api.import_config import connector_flags  # noqa: E402
from stable_guard import WIDGET_NAMES  # noqa: E402

DASHBOARD_TITLE = pack.DASHBOARD_TITLE

# After a connector import the integration workers restart for a few minutes and box reads
# fail ("Unknown error occurred"). Reads and idempotent writes after the import retry for
# this long, with backoff, before failing with a clear message. Live: a stable box was still
# failing these reads after 172s, and a box with slow integration workers outlasted 294s twice,
# so the window is 20 minutes (STABLE_RETRY_WINDOW=<seconds> overrides it): a loaded box
# outlasted the earlier 10 minutes (reads still failing at 574s). The window is per read, and
# the first read after the import is what waits out the restart. A run that still gives up
# is safe: the install record is "pending" and the next run resumes.
RETRY_WINDOW = float(os.environ.get("STABLE_RETRY_WINDOW") or 1200.0)
RETRY_FIRST_DELAY = 2.0
RETRY_MAX_DELAY = 30.0
_sleep = time.sleep
_clock = time.monotonic


def is_transient(exc: BaseException) -> bool:
    """A box error worth retrying: a 5xx, no HTTP status at all (a dropped connection, an
    unparseable body), or pyfsr's empty "Unknown error occurred". Auth, 4xx validation and
    not-found errors are real and never retried."""
    import requests
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    try:
        from pyfsr.exceptions import APIError, ResponseParseError
    except ImportError:  # pragma: no cover
        return False
    if isinstance(exc, ResponseParseError):
        return True
    if isinstance(exc, APIError):
        status = getattr(exc, "status_code", None)
        return status is None or status >= 500 or "unknown error occurred" in str(exc).lower()
    return False


def retry_transient(fn, what: str, window: float | None = None):
    """Call fn(); on a transient box error retry with backoff for `window` seconds, then fail."""
    window = RETRY_WINDOW if window is None else window
    start, delay, tries = _clock(), RETRY_FIRST_DELAY, 0
    while True:
        try:
            return fn()
        except Exception as e:  # noqa: BLE001  (filtered by is_transient)
            if not is_transient(e):
                raise
            tries += 1
            if _clock() - start + delay > window:
                raise SystemExit(f"stable: {what} still failing after {tries} tries over "
                                 f"{int(_clock() - start)}s ({e}); the box may still be restarting "
                                 f"its integration workers. Re-run `make stable`: the install resumes.") from e
            _say(f"retry     : {what}: {e} (box still settling; try {tries}, "
                 f"{int(_clock() - start)}s of {int(window)}s used, again in {delay:.0f}s)")
            _sleep(delay)
            delay = min(delay * 2, RETRY_MAX_DELAY)


# Builds a new client (set by main). Live: after an import a long-lived client kept failing a
# read for the whole 20-minute window while a fresh process read it at once, twice; so after
# FRESH_AFTER transient failures each retry also gets a newly built client.
_fresh_client = None
FRESH_AFTER = 3


def retrying(what: str):
    """Decorator for an idempotent box step (client first) that retries on transient errors."""
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            n = {"tries": 0}

            def call():
                n["tries"] += 1
                if n["tries"] > FRESH_AFTER and _fresh_client is not None and a:
                    out = f(_fresh_client(), *a[1:], **kw)
                    _say(f"retry     : {what}: a fresh client succeeded after {n['tries'] - 1} failures")
                    return out
                return f(*a, **kw)
            return retry_transient(call, what)
        return wrapper
    return deco


def _say(msg: str) -> None:
    print(f"stable: {msg}", flush=True)


def _pip_python() -> str:
    """An interpreter with pip: the dev venv has none, and wheel builds need pip."""
    for c in ("python3", "python3.12", "/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"):
        if shutil.which(c) and subprocess.run([c, "-m", "pip", "--version"], capture_output=True).returncode == 0:
            return shutil.which(c) or c
    raise SystemExit("stable: no pip-capable python3 to build the framework wheel")


def build_framework_wheel(framework: Path, out: Path, sha: str) -> tuple[Path, str]:
    """The fsr_playbooks wheel from the framework's main checkout (packaging/fsr_playbooks)."""
    wheel_dir = out / "framework"
    shutil.rmtree(wheel_dir, ignore_errors=True)
    wheel_dir.mkdir(parents=True)
    subprocess.run([_pip_python(), "-m", "pip", "wheel", "--no-deps", "-q", "-w", str(wheel_dir),
                    str(framework / "packaging" / "fsr_playbooks")], check=True)
    wheels = sorted(wheel_dir.glob("fsr_playbooks-*-py3-none-any.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"stable: expected one fsr_playbooks wheel, found {[w.name for w in wheels]}")
    wheel = wheels[0]
    ver = wheel.name[len("fsr_playbooks-"):].split("-py3-none-any")[0]
    # hatch-vcs stamps the commit into the version (+g<sha>): the wheel must be the framework HEAD.
    # A build exactly on a release tag carries no +g<sha>; then the tag v<ver> must point at HEAD.
    tags = subprocess.run(["git", "-C", str(framework), "tag", "--points-at", sha],
                          capture_output=True, text=True).stdout.split()
    if sha[:7] not in ver and f"v{ver}" not in tags:
        raise SystemExit(f"stable: framework wheel {ver} does not carry HEAD {sha[:9]}; the checkout moved")
    return wheel, ver


def build_connector(conn: Path, wheel: Path, out: Path) -> Path:
    conn_out = out / "connector"
    shutil.rmtree(conn_out, ignore_errors=True)
    conn_out.mkdir(parents=True)
    env = {**os.environ, "FSR_PLAYBOOKS_WHEEL": str(wheel), "FSR_TGZ_DIR": str(conn_out)}
    subprocess.run(["bash", str(conn / "scripts" / "build.sh")], cwd=conn, env=env, check=True)
    tgzs = sorted(conn_out.glob("connector-fsr-agentic-assistant-*.tgz"))
    if len(tgzs) != 1:
        raise SystemExit(f"stable: expected one connector tarball, found {[t.name for t in tgzs]}")
    return tgzs[0]


def build_widgets(monorepo: Path, out: Path, widgets_src: Path) -> dict[str, Path]:
    """Pack both widgets fresh through the harness packager (no server, no cached tgz)."""
    wid_out = out / "widgets"
    shutil.rmtree(wid_out, ignore_errors=True)
    wid_out.mkdir(parents=True)
    harness = monorepo / "fortisoar-widget-harness"
    js = ("const p=require(process.argv[1]);"
          "p.packageWidget(process.argv[2],process.argv[3])"
          ".then(r=>console.log(JSON.stringify({archivePath:r.archivePath,version:r.version,name:r.widgetName})))"
          ".catch(e=>{console.error(e.message);process.exit(1)})")
    tgzs: dict[str, Path] = {}
    for name in WIDGET_NAMES:
        wdir = widgets_src / name / "widget"
        r = subprocess.run(["node", "-e", js, str(harness / "packager.js"), str(wdir), str(wid_out)],
                           cwd=harness, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"stable: packing {name} failed: {r.stderr.strip()[-400:]}")
        info = json.loads(r.stdout.strip().splitlines()[-1])
        tgzs[name] = Path(info["archivePath"])
        _say(f"widget    : {info['name']} {info['version']} (packed fresh)")
    return tgzs


def build_pack(conn_tgz: Path, widget_tgz: dict[str, Path], fw_ver: str, out: Path, widgets_src: Path) -> Path:
    zip_out = out / "agentic-assistant-stable.zip"
    argv = ["-o", str(zip_out), "--no-bundle", "--connector-tgz", str(conn_tgz),
            "--framework-version", fw_ver, "--widgets-src", str(widgets_src)]
    for name, path in widget_tgz.items():
        argv += ["--widget-tgz", f"{name}={path}"]
    rc = pack.main(argv)
    if rc != 0 or not zip_out.is_file():
        raise SystemExit("stable: pack build failed")
    return zip_out


def expected_versions(conn: Path, widgets_src: Path) -> dict:
    """What the package carries, from the checkouts' own info.json files."""
    conn_info = json.loads((conn / "connector-fsr-agentic-assistant" / "info.json").read_text())
    widgets = {}
    for name in WIDGET_NAMES:
        info = json.loads((widgets_src / name / "widget" / "info.json").read_text())
        widgets[name] = info["version"]
    return {"connector": {"name": conn_info["name"], "version": conn_info["version"]},
            "widgets": widgets}


def record_path(out: Path, box: str) -> Path:
    return out / f"installed-{box}.json"


PENDING = "pending"


def _vtuple(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in str(v).split("."))


def content_keys(conn: Path, widgets_src: Path, fw_ver: str, widget_names) -> dict[str, str]:
    """What each artifact actually packages, keyed on content rather than repo HEAD.

    connector = the git tree of connector-fsr-agentic-assistant/ plus the bundled framework
    wheel version (the packaged connector carries both); widget = the git tree of widget/.
    A commit that changes only scripts or docs leaves these keys unchanged.
    """
    def tree(repo: Path, sub: str) -> str:
        r = subprocess.run(["git", "-C", str(repo), "rev-parse", f"HEAD:{sub}"],
                           capture_output=True, text=True)
        if r.returncode != 0 or not r.stdout.strip():
            raise SystemExit(f"stable: cannot read the packaged tree {repo}:{sub} ({r.stderr.strip()})")
        return r.stdout.strip()

    keys = {"connector-fsr-agentic-assistant": f"{tree(conn, 'connector-fsr-agentic-assistant')}+fw{fw_ver}"}
    for w in widget_names:
        keys[w] = tree(widgets_src / w, "widget")
    return keys


@retrying("planning the install")
def plan_conflicts(client, state: dict, content: dict, expect: dict) -> tuple[dict, list[dict]]:
    """(actions, conflicts) for EVERY artifact (connector, each widget), never stopping at the first.

    The stable install installs EXACTLY the repo's info.json versions. The importer's
    auto-bump is off, because it moves a box that already has the version to the next
    patch on every run. Each artifact is keyed on its packaged content (content_keys).
      - version not on the box                       -> install
      - same version, same content as recorded        -> skip (already there)
      - same version, different content (or no record) -> conflict "same-version": bump the version
      - box holds a NEWER version                     -> conflict "newer" (the importer would skip the older tarball)
    A record with status "pending" (written before the import) turns the "skip" case into
    "resume": the artifact is on the box (an import landed, or a widget sits as a draft) but
    the run never finished; the remaining steps (default config, publish, verify) run again.
    A conflict is {name, kind, version, reason, message}; the actions of the others are still returned.
    """
    rec = (state or {}).get("artifacts", {})
    actions: dict[str, str] = {}
    conflicts: list[dict] = []
    cname = expect["connector"]["name"]
    arts = [("connector", cname, expect["connector"]["version"], content[cname])]
    arts += [("widget", w, v, content[w]) for w, v in expect["widgets"].items()]
    for kind, name, ver, key in arts:
        if kind == "connector":
            on_box = [str(c.version) for c in client.connectors.list_configured(refresh=True) if c.name == name]
        else:
            on_box = [str(r.version) for r in client.widgets.list(name=name)]
        mine = rec.get(name, {})
        if ver in on_box:
            if mine.get("version") == ver and mine.get("content") == key:
                actions[name] = "resume" if (state or {}).get("status") == PENDING else "skip"
                continue
            conflicts.append({"name": name, "kind": kind, "version": ver, "reason": "same-version", "message":
                f"{name} {ver} is already on the box with different packaged content "
                f"(recorded {(mine.get('content') or 'none')[:12]}, repo {key[:12]}). The installer never "
                f"reinstalls a version."})
            continue
        newer = [v for v in on_box if _vtuple(v) > _vtuple(ver)]
        if newer:
            conflicts.append({"name": name, "kind": kind, "version": ver, "reason": "newer", "message":
                f"the box holds {name} {max(newer, key=_vtuple)}, newer than the repo's {ver}; the "
                f"importer would skip the older tarball. Bump the repo past it."})
            continue
        actions[name] = "install"
    return actions, conflicts


def conflict_text(conflicts: list[dict], box: str = "<alias>", record: "Path | None" = None) -> str:
    """ALL the conflicts at once, with the one command that resolves them."""
    lines = [f"stable: {len(conflicts)} artifact(s) cannot be installed as they are:"]
    lines += [f"  - {c['message']}" for c in conflicts]
    if record is not None and not record.is_file():
        lines.append(f"  (no install record at {record}: a same-version artifact is only recognised as already "
                     f"installed by the record of the run that installed it)")
    lines.append("One command bumps every one of them on integration, proves and promotes the bumps: "
                 "make batch-ship BOX=<experimental alias> (its auto-bump step patch-bumps each package whose content "
                 "changed under its version; FORCE_BUMP=<conn,agenticAssistant,agenticAssistantMonitor> names one no "
                 f"record explains), then make stable BOX={box} again")
    return "\n".join(lines)


def plan_install(client, state: dict, content: dict, expect: dict) -> dict:
    """plan_conflicts, refusing with the COMPLETE list when anything conflicts."""
    actions, conflicts = plan_conflicts(client, state, content, expect)
    if conflicts:
        raise SystemExit(conflict_text(conflicts, os.environ.get("BOX") or "<alias>"))
    return actions


def run_import(client, zip_path: Path, install_connector: bool) -> dict:
    """The Import Wizard, driven through pyfsr: upload, options, trigger, wait, verify.

    bump_existing is OFF: the stable install installs exactly the repo's versions (see
    plan_install). The connector is forced to install only when this run carries a new
    connector version (an existing connector is marked includeInstall=false by the importer).
    """
    def _opts(o):
        return connector_flags(o, include_install=True) if install_connector else o
    job = client.import_config.import_file(
        str(zip_path), wait=True, bump_existing=False, retire_superseded=False,
        verify=True, timeout=1200, settle=True, settle_timeout=600, modify_options=_opts)
    status = str(getattr(job, "status", "") or "")
    if status.strip().lower() != "import complete":
        raise SystemExit(f"stable: import ended in status {status!r}: {getattr(job, 'errorMessage', '')}")
    return {"status": status}

@retrying("reading the default configuration")
def default_config_name(client, connector: str) -> "str | None":
    """The name of the connector's default configuration on the box, or None."""
    for c in client.connectors.list_configurations(connector=connector):
        if getattr(c, "default", False):
            return c.name
    return None


def keep_default_config(client, connector: str, before: "str | None") -> "str | None":
    """Put the box's default configuration back after an import changed it.

    Live (card #212): every Import Wizard install of the pack made the bundled
    config the default, so the stable demo box silently moved off the config
    the owner set (FortiAI) onto Haiku. The owner's choice wins: when the
    default before the import still exists and is no longer the default, it is
    set back (pyfsr set_default_configuration: the flag only, credentials kept).
    Returns the name restored, or None when nothing changed."""
    if not before:
        return None
    after = default_config_name(client, connector)
    if after == before:
        return None
    names = retry_transient(lambda: {c.name for c in client.connectors.list_configurations(connector=connector)},
                            "listing configurations")
    if before not in names:
        _say(f"config    : the default before the import ({before!r}) is gone; leaving {after!r}")
        return None
    retry_transient(lambda: client.connectors.set_default_configuration(connector, name=before),
                    "restoring the default configuration")
    if default_config_name(client, connector) != before:
        raise SystemExit(f"stable: could not restore the default config {before!r} (box shows {after!r})")
    _say(f"config    : the import made {after!r} the default; restored {before!r}")
    return before


@retrying("publishing the widgets")
def publish_and_retire(client, expect: dict, bumps: list[dict]) -> None:
    """The wizard lands widgets as drafts. Publish the expected version of each widget,
    then retire the other installed versions that no dashboard still names."""
    bumped_to = {b["name"]: b["to"] for b in bumps}
    for name, ver in expect["widgets"].items():
        want = bumped_to.get(name, ver)
        recs = client.widgets.list(name=name)
        for r in recs:
            if str(r.version) == want and r.draft and not r.installed:
                client.widgets.publish(r.uuid)
                _say(f"published : {name} {want}")
        recs = client.widgets.list(name=name)
        if not any(str(r.version) == want and r.installed for r in recs):
            raise SystemExit(f"stable: widget {name} {want} did not publish to installed")
        dash = client.get("/api/3/dashboard", params={"$limit": 1000})
        rows = dash.get("hydra:member", dash) if isinstance(dash, dict) else dash
        text = json.dumps(rows)
        for r in recs:
            if str(r.version) != want and f"{name}-{r.version}" not in text:
                client.widgets.remove(r.uuid)
                _say(f"retired   : {name} {r.version} (no dashboard names it)")


def ensure_workers(client, connector: str, version: str, tgz: "Path | None") -> None:
    """After EVERY stable install (new, resumed or skipped) every integrations worker must run the
    installed code. Live: the Import Wizard does not reliably refresh the long-lived workers, and a
    reading taken before they settle is a coin flip. So: probe every worker; when one is stale,
    recycle them over REST (connector republish, no ssh) and probe again; still wrong = fail loudly
    (the record stays, so the next `make stable` re-checks without re-importing)."""
    import verify_workers as vw
    from fsr_live import LiveFSR
    build_id = None
    if tgz is not None and Path(tgz).is_file():
        from build_fingerprint import from_tarball
        build_id = from_tarball(Path(tgz))
    fsr = LiveFSR(config="", version=version, client=client)
    rc = vw.verify_and_recycle(version, max_calls=120, settle=25, verbose=False, build_id=build_id,
                               fsr=fsr, recycle=True)
    if rc != 0:
        raise SystemExit(f"stable: not every worker is on {connector} {version} (see above), even after a "
                         f"recycle. Re-run `make stable BOX=<alias>`: nothing is re-imported.")
    _say(f"workers   : every worker is on {version}")


# A scheduled hunt or task fires a runner playbook the connector GENERATED. The Import Wizard install
# does not know those playbooks and has dropped them (live, twice), leaving the scheduler row firing
# into nothing. Each prefix maps to the connector op that rebuilds the runner from the stored definition.
RUNNER_REPUSH = (("agent-hunt:", "save_hunt"), ("agent-sched:", "update_scheduled_task"))


def missing_runner_rows(rows: list[dict], exists) -> list[tuple[str, str, str]]:
    """(schedule name, op, definition name) for each enabled scheduler row that references a runner
    playbook which is gone. `exists(iri)` says whether the playbook is on the box."""
    out = []
    for r in rows:
        name = str(r.get("name") or "")
        iri = (r.get("kwargs") or {}).get("wf_iri")
        if not iri or not r.get("enabled", True):
            continue
        for prefix, op in RUNNER_REPUSH:
            if name.startswith(prefix) and not exists(iri):
                out.append((name, op, name[len(prefix):]))
    return out


def repush_runners(rows: list[dict], exists, run_op) -> dict:
    """Rebuild every missing runner: `run_op(op, params)` returns the op's result dict. Returns
    {"restored": [names], "unresolved": [(name, why)]}; an unresolved one has no stored definition
    to rebuild from (an orphan scheduler row)."""
    restored, unresolved = [], []
    for sched, op, defname in missing_runner_rows(rows, exists):
        try:
            res = run_op(op, {"name": defname})
        except Exception as e:  # noqa: BLE001
            unresolved.append((sched, f"{type(e).__name__}: {str(e)[:100]}"))
            continue
        if isinstance(res, dict) and res.get("ok"):
            restored.append(sched)
        else:
            unresolved.append((sched, str((res or {}).get("message") or (res or {}).get("error") or res)[:120]))
    return {"restored": restored, "unresolved": unresolved}


AUTO_TRIAGE_NAME = "Agentic Assistant Auto-Triage -- {module}"


def read_auto_triage(client, module: str = "alerts") -> "dict | None":
    """The box's auto-triage trigger settings (agent config, severities, sources, notify target,
    enabled), read from the playbook the connector generated, or None when there is none. There is no
    other copy of these settings, so they are read BEFORE the install and used to rebuild it after."""
    q = {"logic": "AND", "filters": [{"field": "name", "operator": "eq", "value": AUTO_TRIAGE_NAME.format(module=module)}]}
    r = client.post("/api/query/workflows?$limit=1", q)
    r = r if isinstance(r, dict) else r.json()
    rows = r.get("hydra:member") or []
    if not rows:
        return None
    wf = client.get("/api/3/workflows/" + rows[0]["uuid"] + "?$relationships=true")
    for st in wf.get("steps") or []:
        a = st.get("arguments") or {}
        if a.get("operation") == "auto_triage" or (st.get("name") == "auto_triage"):
            params = a.get("params") or {}
            if isinstance(params, str):
                try:
                    params = json.loads(params.replace("'", '"'))
                except ValueError:
                    params = {}
            return {"module": module, "agent_config": a.get("config"), "enabled": bool(wf.get("isActive")),
                    "severities": list(params.get("severities") or []), "sources": list(params.get("sources") or []),
                    "notify_target": params.get("notify_target") or ""}
    return None


def restore_auto_triage(client, connector: str, saved: "dict | None") -> str:
    """After the install: put the auto-triage trigger back if it is gone. Returns what happened."""
    if not saved or not saved.get("agent_config"):
        return "none to restore"
    if read_auto_triage(client, saved["module"]) is not None:
        return "present"
    res = client.connectors.execute(connector, "set_auto_triage", params={
        k: saved[k] for k in ("module", "agent_config", "enabled", "severities", "sources", "notify_target")})
    if not getattr(res, "ok", False) or not (res.data or {}).get("ok"):
        raise SystemExit(f"stable: the auto-triage trigger was dropped by the install and could not be restored: "
                         f"{str(getattr(res, 'message', res.data))[:160]}")
    return "restored"


def ensure_runners(client, connector: str) -> None:
    """After every stable install: re-push the generated runner playbooks the scheduler still names,
    then read the box back (doctor's 'scheduled runners' check) and fail loudly if any is still gone."""
    def get_rows():
        r = client.get("/api/wf/api/scheduled/", params={"format": "json", "offset": 0, "limit": 2147483647})
        return (r or {}).get("hydra:member") or (r or {}).get("results") or []

    def exists(iri: str) -> bool:
        try:
            client.get(iri if iri.startswith("/") else "/" + iri)
            return True
        except Exception as e:  # noqa: BLE001
            if "404" in str(e) or "not found" in str(e).lower():
                return False
            raise

    def run_op(op: str, params: dict) -> dict:
        res = client.connectors.execute(connector, op, params=params)
        return res.data if isinstance(getattr(res, "data", None), dict) else {"ok": bool(getattr(res, "ok", False))}
    # Rounds: a runner can vanish again while the install is still settling (live: a hunt runner that
    # existed at the first look was gone seconds later), so rebuild, wait, re-read, and go round again.
    restored: list[str] = []
    unresolved: list[tuple[str, str]] = []
    left: list = []
    for _ in range(4):
        got = repush_runners(get_rows(), exists, run_op)
        restored += got["restored"]
        unresolved = got["unresolved"] or unresolved
        for n in got["restored"]:
            _say(f"runner    : re-pushed the runner for {n}")
        orphans = {n for n, why in unresolved if "not_found" in why}
        time.sleep(10)
        left = [r for r in missing_runner_rows(get_rows(), exists) if r[0] not in orphans]
        if not left:
            break
    for n in sorted(orphans):
        _say(f"orphan    : {n} points at a missing runner and has no stored definition; disable or delete the row")
    if left:
        raise SystemExit("stable: scheduler rows still point at a missing runner playbook: "
                         + ", ".join(f"{n} ({dict(unresolved).get(n, 'not rebuilt')})" for n, _, _ in left))
    _say("runners   : every enabled hunt and scheduled-task runner playbook exists")


@retrying("reading the box back")
def installed_state(client, expect: dict, bumps: list[dict]) -> dict:
    """Read the box back: the connector and widget versions it now reports."""
    bumped_to = {b["name"]: b["to"] for b in bumps}
    conn_name = expect["connector"]["name"]
    conns = [str(c.version) for c in client.connectors.list_configured(refresh=True) if c.name == conn_name]
    conn_ver = bumped_to.get(conn_name, expect["connector"]["version"])
    if conn_ver not in conns:
        raise SystemExit(f"stable: connector {conn_name} {conn_ver} is not on the box (on box: {conns})")
    widgets: dict[str, str] = {}
    for name, ver in expect["widgets"].items():
        want = bumped_to.get(name, ver)
        recs = [r for r in client.widgets.list(name=name) if str(r.version) == want]
        if not recs or not recs[0].installed:
            raise SystemExit(f"stable: widget {name} {want} is not installed on the box")
        widgets[name] = want
    dash = client.get("/api/3/dashboard", params={"$limit": 1000})
    rows = dash.get("hydra:member", dash) if isinstance(dash, dict) else dash
    if not any(r.get("displayName") == DASHBOARD_TITLE for r in rows):
        raise SystemExit(f"stable: dashboard {DASHBOARD_TITLE!r} is not on the box")
    return {"connector": conn_ver, "widgets": widgets, "dashboard": DASHBOARD_TITLE}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build-only", action="store_true", help="build the package; do not touch the box")
    ap.add_argument("--preflight", action="store_true",
                    help="read the box and print every artifact that cannot be installed as it is (JSON on the last line); "
                         "builds and uploads nothing; exit 3 when there are conflicts")
    args = ap.parse_args(argv)

    conn = HERE.parent
    monorepo = Path(os.environ["MONOREPO"])
    widgets_src = Path(os.environ.get("WIDGETS_SRC") or monorepo / "widgets-src")
    framework = Path(os.environ["FRAMEWORK"])
    out = Path(os.environ.get("DIST_STABLE") or conn / "dist" / "stable")
    out.mkdir(parents=True, exist_ok=True)

    def head(p: Path) -> str:
        return subprocess.run(["git", "-C", str(p), "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()

    heads = {"fsr_all_widgets": head(monorepo), "fsr-playbook-framework": head(framework),
             "conn_main": head(conn), **{w: head(widgets_src / w) for w in WIDGET_NAMES}}
    _say("heads     : " + ", ".join(f"{k} {v[:9]}" for k, v in heads.items()))

    wheel, fw_ver = build_framework_wheel(framework, out, heads["fsr-playbook-framework"])
    _say(f"framework : fsr-playbooks {fw_ver} (built from main, bundled)")
    expect = expected_versions(conn, widgets_src)
    content = content_keys(conn, widgets_src, fw_ver, [w for w in expect["widgets"]])
    _say("content   : " + ", ".join(f"{k} {v[:12]}" for k, v in content.items()))
    client = rec = state = actions = None
    box = os.environ.get("BOX", "")
    if not args.build_only:
        # Preflight: every artifact against the box BEFORE anything is built or uploaded, all conflicts at once.
        from pyfsr import FortiSOAR  # the box is reached through the registry env file only
        client = FortiSOAR.from_env_file(os.environ["BOX_ENV"])
        global _fresh_client
        _fresh_client = lambda: FortiSOAR.from_env_file(os.environ["BOX_ENV"])
        rec = record_path(out, box)
        state = json.loads(rec.read_text()) if rec.is_file() else {}
        actions, conflicts = plan_conflicts(client, state, content, expect)
        if args.preflight:
            print(json.dumps({"box": box, "actions": actions, "conflicts": conflicts,
                              "record": str(rec), "record_found": rec.is_file(),
                              "record_status": state.get("status")}))
            return 3 if conflicts else 0
        if conflicts:
            raise SystemExit(conflict_text(conflicts, box or "<alias>", rec))
    conn_tgz = build_connector(conn, wheel, out)
    _say(f"connector : {conn_tgz.name}")
    widget_tgz = build_widgets(monorepo, out, widgets_src)
    zip_path = build_pack(conn_tgz, widget_tgz, fw_ver, out, widgets_src)
    _say(f"pack      : {zip_path.name} ({zip_path.stat().st_size // 1024} KB)")
    if args.build_only:
        print(json.dumps({"zip": str(zip_path), "framework": fw_ver, "heads": heads, "expect": expect}, indent=2))
        return 0

    auto_triage_before = read_auto_triage(client)
    for name, act in actions.items():
        _say(f"plan      : {name} -> {act}")
    cname0 = expect["connector"]["name"]
    planned = {cname0: {"version": expect["connector"]["version"], "content": content[cname0],
                        "head": heads["conn_main"]}}
    planned.update({w: {"version": v, "content": content[w], "head": heads[w]}
                    for w, v in expect["widgets"].items()})
    if all(a == "skip" for a in actions.values()):
        _say("box       : already carries these exact versions at these heads (nothing uploaded)")
    else:
        if "install" in actions.values():
            _say("import    : uploading the pack through the Import Wizard (this takes a few minutes)")
            default_before = default_config_name(client, cname0)
            # The record goes down BEFORE the import: a crash after it resumes, never needs --force.
            rec.write_text(json.dumps({"status": PENDING, "heads": heads, "framework": fw_ver,
                                       "default_config_before": default_before, "artifacts": planned}, indent=2))
            run_import(client, zip_path, install_connector=actions[cname0] == "install")
        else:
            _say("resume    : the pack is already on the box (an earlier run did not finish); "
                 "finishing the default config, publish and verify")
            default_before = state.get("default_config_before")
        keep_default_config(client, cname0, default_before)
        publish_and_retire(client, expect, [])
    installed = installed_state(client, expect, [])
    ensure_workers(client, cname0, expect["connector"]["version"], conn_tgz)
    ensure_runners(client, cname0)
    _say("auto-triage: " + restore_auto_triage(client, cname0, auto_triage_before))
    rec.write_text(json.dumps({"status": "installed", "heads": heads, "framework": fw_ver,
                               "installed": installed, "artifacts": planned}, indent=2))
    result = {"skipped": all(a == "skip" for a in actions.values()), "installed": installed,
              "actions": actions}
    inst = result["installed"]
    _say(f"verified  : connector {inst['connector']}; widgets " +
         ", ".join(f"{k} {v}" for k, v in inst["widgets"].items()) + f"; dashboard {inst['dashboard']}")
    print(json.dumps({"box": box, "framework": fw_ver, "heads": heads, **result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
