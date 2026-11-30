"""Shift summary (X6): an end-of-shift digest for a time window.

Every number comes from stored data, computed here with no model: the cases the
assistant handled (the Monitor's own rows), what is waiting for a human, the
notable verdicts, the sources that would have helped most, and what the
scheduled hunts found. The text rendering is a fixed template over those
numbers, so a copy or export reads the same as the view.

`build_shift_digest` is pure over the store, and the result carries a `subject`
and `text`. With `notify` set, shift_summary hands them to the configured
notification channel (see ops_notify); a model could rephrase the prose without
touching a figure.
"""
from __future__ import annotations

import time
from typing import Any

from .ops_common import _check_params, _err
from .ops_monitor import (
    _build_rows, _hours, _would_help_summary,
)
from .ops_hunts import OUTCOME_LABELS
from .pydantic_models import ShiftSummaryParams

_DEFAULT_HOURS = 8
_MAX_HOURS = 24 * 31
_TOP = 5            # notable verdicts and would-help items listed
_TOP_WAITING = 10   # waiting cases listed (the count is always the full total)

_NOTABLE = ("true_positive", "suspicious")
_NOTABLE_LABELS = {"true_positive": "True positive", "suspicious": "Suspicious"}


def _case_line(r: dict) -> dict:
    return {"record_name": r.get("record_name"), "record_iri": r.get("record_iri"),
            "verdict": r.get("verdict"), "confidence": r.get("confidence"),
            "action": r.get("action"), "reasons": list(r.get("reasons") or []),
            "priority": r.get("_priority"), "at": r.get("at")}


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def build_shift_digest(since: float, until: float, params: dict | None = None) -> dict:
    """The digest for [since, until) as plain data (see the module doc)."""
    from .storage import default_storage
    storage = default_storage()
    hours = (until - since) / 3600.0
    # _build_rows reads from `since` to now; the window's end is cut here.
    rows, _ = _build_rows(params or {}, (time.time() - since) / 3600.0, True, False)
    rows = [r for r in rows if r["at"] < until]

    handled = {
        "triaged": len(rows),
        "closed": sum(1 for r in rows if r["_closed"]),
        "handled": sum(1 for r in rows if r["bucket"] == "handled"),
        "sent_to_you": sum(1 for r in rows if r["action_kind"] == "escalated"),
        "grouped": sum(max(0, (r.get("group_size") or 1) - 1) for r in rows),
        "deferred": storage.triage_deferred_count(since, until),
        "would_have_acted": sum(1 for r in rows if r["action_kind"] == "would_have"),
        "reopened": sum(1 for r in rows if r["bucket"] == "reopened"),
    }

    waiting_rows = sorted((r for r in rows if r["bucket"] == "needs_you"),
                          key=lambda r: (r["_rank"] or 9, -r["at"]))
    waiting = {"total": len(waiting_rows),
               "cases": [_case_line(r) for r in waiting_rows[:_TOP_WAITING]]}

    notable_rows = sorted((r for r in rows if r["_disposition"] in _NOTABLE),
                          key=lambda r: (r["_disposition"] != "true_positive",
                                         -(r.get("confidence") or 0), -r["at"]))
    notable = {"total": len(notable_rows),
               "cases": [_case_line(r) for r in notable_rows[:_TOP]]}

    help_ = _would_help_summary(rows)
    would_help = {"uncertain": help_["uncertain"], "with_help": help_["with_help"],
                  "items": [{"label": i["label"], "problem": i["problem"],
                             "cases": i["cases"]} for i in help_["items"][:_TOP]]}

    runs = storage.list_hunt_runs(None, limit=10000, since=since, until=until)
    by_outcome = {k: sum(1 for r in runs if r["outcome"] == k) for k in OUTCOME_LABELS}
    findings = [{"hunt": r["hunt_name"], "summary": r.get("summary"),
                 "severity": r.get("severity"), "confidence": r.get("confidence"),
                 "case_iri": r.get("case_iri"), "case_action": r.get("case_action"),
                 "at": r["started_at"]} for r in runs if r["outcome"] == "finding"]
    hunts = {"runs": len(runs), "findings": by_outcome["finding"],
             "quiet": by_outcome["quiet"], "inconclusive": by_outcome["inconclusive"],
             "failed": by_outcome["error"], "cases": findings[:_TOP_WAITING]}

    digest = {"from": since, "to": until, "hours": round(hours, 2),
              "handled": handled, "waiting": waiting, "notable": notable,
              "would_help": would_help, "hunts": hunts}
    digest["subject"] = f"Shift summary: {_stamp(since)} to {_stamp(until)}"
    digest["text"] = render_text(digest)
    return digest


def _n(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"


def render_text(d: dict) -> str:
    """The digest as plain text: a fixed template over the numbers in `d`."""
    h, w, n, wh, hu = d["handled"], d["waiting"], d["notable"], d["would_help"], d["hunts"]
    lines = [d["subject"], ""]
    lines += ["What the assistant handled",
              f"- Triaged {_n(h['triaged'], 'case')}: {h['handled']} handled, "
              f"{h['closed']} closed for you, {h['sent_to_you']} sent to you.",
              f"- Grouped {_n(h['grouped'], 'related alert')} under a lead case"
              f"; {h['deferred']} held back by the storm cap.",
              f"- {_n(h['would_have_acted'], 'case')} where it would have acted if allowed; "
              f"{h['reopened']} closed, then reopened.", ""]
    lines.append(f"Waiting for you ({w['total']})")
    if not w["cases"]:
        lines.append("- Nothing is waiting on you.")
    for c in w["cases"]:
        why = f" - {c['reasons'][0]}" if c["reasons"] else ""
        prio = f"{c['priority']} " if c["priority"] else ""
        lines.append(f"- {prio}{c['record_name'] or 'Unnamed case'}{why}")
    if w["total"] > len(w["cases"]):
        lines.append(f"- and {w['total'] - len(w['cases'])} more.")
    lines += ["", f"Notable verdicts ({n['total']})"]
    if not n["cases"]:
        lines.append("- No confirmed or suspicious verdicts.")
    for c in n["cases"]:
        conf = f", {round(c['confidence'] * 100)}% confident" if c["confidence"] is not None else ""
        lines.append(f"- {c['record_name'] or 'Unnamed case'}: {c['verdict']}{conf}")
    lines += ["", "Would help most"]
    if not wh["items"]:
        lines.append(f"- No missing or failing source held back {_n(wh['uncertain'], 'uncertain case')}."
                     if wh["uncertain"] else "- No uncertain cases.")
    for i in wh["items"]:
        lines.append(f"- {i['problem']}: would have helped {_n(i['cases'], 'uncertain case')}.")
    lines += ["", "Scheduled hunts",
              f"- {_n(hu['runs'], 'run')}: {hu['findings']} found something, "
              f"{hu['quiet']} quiet, {hu['inconclusive']} inconclusive, {hu['failed']} failed."]
    for f in hu["cases"]:
        lines.append(f"- {f['hunt']}: {f['summary'] or 'a finding'}")
    return "\n".join(lines) + "\n"


# Email clients collapse the plain text into one blob (newlines are not markup),
# so a notification to an email channel sends this HTML instead. It is the SAME
# numbers and wording as render_text -- just formatted -- with inline styles
# (clients strip <style>/classes) and every record-supplied string escaped.
_FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
_PRIO_COLOR = {"P1": "#dc2626", "P2": "#ea580c", "P3": "#ca8a04", "P4": "#6b7280"}


def _prio_badge(prio: str | None) -> str:
    if not prio:
        return ""
    import html as _h
    color = _PRIO_COLOR.get(prio, "#6b7280")
    return (f'<span style="display:inline-block;{_FONT}font-size:11px;font-weight:700;'
            f'color:#ffffff;background:{color};border-radius:4px;padding:1px 6px;'
            f'margin-right:8px;">{_h.escape(prio)}</span>')


# Palette: a FortiSOAR-red header band, ink text on a white card, muted labels.
_ACCENT = "#da2821"
_INK = "#111827"
_MUTE = "#6b7280"
_LINE = "#eef0f3"


def _hdr(title: str) -> str:
    return (f'<div style="{_FONT}font-size:12px;font-weight:700;text-transform:uppercase;'
            f'letter-spacing:.06em;color:{_MUTE};margin:24px 0 8px;">{title}</div>')


def _row(inner: str) -> str:
    return (f'<div style="{_FONT}font-size:14px;color:{_INK};line-height:1.5;'
            f'padding:8px 0;border-bottom:1px solid {_LINE};">{inner}</div>')


def _section(title: str, items: list[str], empty: str | None = None) -> str:
    if not items:
        return _hdr(title) + (f'<div style="{_FONT}font-size:14px;color:#9ca3af;'
                              f'padding:8px 0;">{empty or "Nothing to report."}</div>')
    return _hdr(title) + "".join(_row(it) for it in items)


def _verdict_pill(verdict: str | None, confidence: float | None) -> str:
    import html as _h
    v = str(verdict or "").lower()
    color = ("#b91c1c" if "true positive" in v
             else "#c2410c" if "suspicious" in v else "#4b5563")
    txt = _h.escape(str(verdict or "verdict"))
    if confidence is not None:
        txt += f" &middot; {round(confidence * 100)}%"
    return (f'<span style="{_FONT}display:inline-block;font-size:11px;font-weight:700;'
            f'color:#ffffff;background:{color};border-radius:10px;padding:2px 9px;">{txt}</span>')


def _record_url(base_url: str | None, record_iri: str | None) -> str | None:
    """A FortiSOAR UI deep-link for a record IRI (/api/3/<module>/<uuid> ->
    <base>/modules/<module>/<uuid>), or None when there is no base URL or the
    IRI is not a record path. `base_url` is the admin's ui_base_url config."""
    if not base_url or not record_iri:
        return None
    parts = [p for p in str(record_iri).split("/") if p]
    if len(parts) >= 4 and parts[0] == "api":
        return f"{base_url.rstrip('/')}/modules/{parts[-2]}/{parts[-1]}"
    return None


def render_html(d: dict, base_url: str | None = None) -> str:
    """The digest as email-friendly HTML. Same content as render_text, laid out
    with a header band, the handled numbers as stat tiles, a verdict pill and a
    footer button. When `base_url` is set, each case name links to its record in
    the FortiSOAR UI and the footer button opens the Monitor."""
    import html as _h
    esc = _h.escape

    def _name(c):
        """The case name, escaped, linked to its record when base_url is set."""
        label = esc(c["record_name"] or "Unnamed case")
        url = _record_url(base_url, c.get("record_iri"))
        if url:
            return (f'<a href="{esc(url)}" style="color:#2563eb;'
                    f'text-decoration:none;">{label}</a>')
        return label

    def _tile(num, label, color=_INK):
        return (f'<td width="25%" style="{_FONT}text-align:center;padding:10px 6px;'
                f'background:#f8fafc;border:1px solid {_LINE};border-radius:8px;">'
                f'<div style="{_FONT}font-size:24px;font-weight:800;color:{color};'
                f'line-height:1;">{num}</div>'
                f'<div style="{_FONT}font-size:11px;color:{_MUTE};margin-top:4px;'
                f'text-transform:uppercase;letter-spacing:.04em;">{label}</div></td>')

    h, w, n, wh, hu = d["handled"], d["waiting"], d["notable"], d["would_help"], d["hunts"]

    stats = (f'<table role="presentation" width="100%" cellspacing="8" cellpadding="0" '
             f'style="margin:6px 0 2px;border-collapse:separate;"><tr>'
             f'{_tile(h["triaged"], "Triaged")}'
             f'{_tile(h["sent_to_you"], "Sent to you", _ACCENT)}'
             f'{_tile(h["closed"], "Closed")}'
             f'{_tile(h["reopened"], "Reopened")}</tr></table>')
    handled_note = (f'Grouped {_n(h["grouped"], "related alert")} under a lead case; '
                    f'{h["deferred"]} held back by the storm cap. '
                    f'{_n(h["would_have_acted"], "case")} where it would have acted '
                    f'if allowed.')

    waiting = []
    for c in w["cases"]:
        why = (f' <span style="color:{_MUTE};">&mdash; {esc(c["reasons"][0])}</span>'
               if c["reasons"] else "")
        waiting.append(f'{_prio_badge(c["priority"])}{_name(c)}{why}')
    if w["total"] > len(w["cases"]):
        waiting.append(f'<span style="color:{_MUTE};">and '
                       f'{w["total"] - len(w["cases"])} more.</span>')

    notable = [f'{_name(c)} &nbsp;{_verdict_pill(c["verdict"], c["confidence"])}'
               for c in n["cases"]]

    help_items = [f'{esc(i["problem"])}: would have helped '
                  f'{_n(i["cases"], "uncertain case")}.' for i in wh["items"]]
    help_empty = (f"No missing or failing source held back "
                  f"{_n(wh['uncertain'], 'uncertain case')}."
                  if wh["uncertain"] else "No uncertain cases.")

    hunts = [f"{_n(hu['runs'], 'run')}: {hu['findings']} found something, "
             f"{hu['quiet']} quiet, {hu['inconclusive']} inconclusive, "
             f"{hu['failed']} failed."]
    for f in hu["cases"]:
        hunts.append(f'{esc(f["hunt"])}: {esc(f["summary"] or "a finding")}')

    subject = str(d["subject"])
    date_range = subject.split(": ", 1)[1] if ": " in subject else subject
    footer = ""
    if base_url:
        footer = (f'<div style="padding:22px 0 4px;"><a href="{esc(base_url.rstrip("/"))}" '
                  f'style="{_FONT}display:inline-block;background:{_INK};color:#ffffff;'
                  f'text-decoration:none;font-size:13px;font-weight:600;padding:10px 18px;'
                  f'border-radius:8px;">Open the Monitor &rarr;</a></div>')

    return "".join([
        f'<div style="{_FONT}background:#f3f4f6;padding:24px 12px;">',
        f'<div style="{_FONT}max-width:640px;margin:0 auto;background:#ffffff;'
        f'border:1px solid {_LINE};border-radius:12px;overflow:hidden;">',
        f'<div style="{_FONT}background:{_ACCENT};padding:16px 20px;">'
        f'<div style="{_FONT}font-size:11px;font-weight:700;letter-spacing:.1em;'
        f'color:#ffd9d6;text-transform:uppercase;">FortiSOAR Agentic Assistant</div>'
        f'<div style="{_FONT}font-size:18px;font-weight:800;color:#ffffff;'
        f'margin-top:3px;">Shift summary</div>'
        f'<div style="{_FONT}font-size:13px;color:#ffe3e1;margin-top:2px;">'
        f'{esc(date_range)}</div></div>',
        '<div style="padding:8px 20px 20px;">',
        _hdr("What the assistant handled"), stats,
        f'<div style="{_FONT}font-size:13px;color:{_MUTE};padding-top:8px;">{handled_note}</div>',
        _section(f"Waiting for you ({w['total']})", waiting, "Nothing is waiting on you."),
        _section(f"Notable verdicts ({n['total']})", notable,
                 "No confirmed or suspicious verdicts."),
        _section("Would help most", help_items, help_empty),
        _section("Scheduled hunts", hunts),
        footer,
        '</div></div></div>',
    ])


def shift_summary(config: dict, params: dict) -> dict:
    """The end-of-shift digest for the last `hours` (default 8), ending at
    `until` (epoch seconds; default now). Deterministic over stored data; the
    reply carries the numbers by section and the same digest as `text`. Read
    only."""
    _check_params(ShiftSummaryParams, params)
    hours = _hours(params, _DEFAULT_HOURS)
    if hours > _MAX_HOURS:
        return _err("bad_window", f"hours must be at most {_MAX_HOURS}, got {hours}")
    until: Any = params.get("until")
    try:
        until = float(until) if until else time.time()
    except (TypeError, ValueError):
        return _err("bad_window", f"until must be epoch seconds, got {until!r}")
    digest = build_shift_digest(until - hours * 3600.0, until, params)
    out = {"ok": True, **digest}
    if params.get("notify"):
        from .ops_notify import notify_shift, notifications_enabled
        sent = notify_shift(config, digest)
        out["notified"] = (sent or {}).get("status") or (
            "off" if not notifications_enabled(config) else None)
    return out
