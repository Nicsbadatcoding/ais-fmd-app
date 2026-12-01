"""
Plan -- a VP plans next semester's events from what the committee did before
(2026-11-27).

Planning a semester used to start from a blank calendar and a list of past
event kinds. This page does the first pass for the VP: from every event the
committee has held and the purchases linked to them, `domain/event_recommender`
works out what usually happens when, how many people come and what each kind
costs. Those suggestions sit on the month calendar as dashed ghosts, and
nothing is planned until the VP picks it -- with Add on its card, the + on its
calendar chip, or "Add all that fit". From then on it is an ordinary planned
event: drag it to another day, click it to edit every field, delete it (after
being asked). "Undo last change" takes back the last move, add, skip or delete.

The page opens on the job, not on finance: one sentence, one labelled budget
bar (planned / room to add / keep free, with the target marked), then the
calendar and the suggestions. The budget input and the share of budget live in
a closed "Budget settings" expander. When the budget is assumed, every figure
says so.

Events with no cost yet are shown as "No cost yet" (never $0), left out of the
totals and said so, and left out of "Add all that fit". Suggestions are grouped
by how reliably they happen (Staples, Occasional, Tried once or twice), each
card says how reliable the event and its cost are in two plain lines, and keeps
its evidence one click away.

The planner (bar, calendar, suggestions) is one `st.fragment`, so a drag, a
pick or a skip redraws only that part. The editor dialog is defined at module
level and opened from the fragment.

Who plans what: a VP plans only their own committee (identity.committee_id),
and the money behind the suggestions is their own committee's transactions
only. The treasurer picks any VP committee; the president can look but not
change anything (`identity.read_only`; the repositories refuse them too).

Saving goes through `repositories.save_planned_event`, which changes only the
fields sent, so a drag sends just the new date.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import inspect
import re
import types
from datetime import date
from html import escape

import pandas as pd
import streamlit as st
from streamlit.errors import StreamlitAPIException

from ais_fmd import auth
from ais_fmd.config import vp_committees
from ais_fmd.config.categories import committee_name
from ais_fmd.data import repositories as repo
from ais_fmd.domain import budgets as budget_domain
from ais_fmd.domain import committee_plan as plan
from ais_fmd.domain import event_ideas
from ais_fmd.domain import game_schedule
from ais_fmd.domain import event_recommender as recommender
from ais_fmd.domain import vp_metrics
from ais_fmd.domain.money import format_currency
from ais_fmd.domain.terms import date_range_for_semester, ordered_semesters
from ais_fmd.ui import committee_charts, plan_calendar as cal, shell, theme

identity = auth.require(auth.Role.OFFICER)
scoped = identity.committee_scoped
can_edit = identity.can_write or (scoped and not identity.read_only)
TODAY = date.today()

shell.environment_banner()

OPEN_KEY = "event_plan_open"      # (mode, ref) to open on this run; tests set it directly
INJECT_KEY = "event_plan_inject"  # a calendar trigger ('{"type": ...}|stamp'); tests set it directly
UNDO_KEY = "event_plan_undo"      # one slot: what "Undo last change" would do
ANNOUNCE_KEY = "event_plan_announce"
HINT_KEY = "event_plan_hint_hidden"
VIEW_KEY = "event_plan_view"
EXPLAINED_KEY = "event_plan_explained"
DEFAULT_SHARE = recommender.DEFAULT_BUDGET_SHARE

# --- Which committee ------------------------------------------------------------

if scoped and identity.committee_id is None:
    shell.page_header("Plan", "Plan next semester's events from what your committee did before.")
    shell.empty_state("No committee assigned to your account", " Ask the treasurer to add your email under Officer Access.")
    st.stop()

if scoped:
    committee_id = int(identity.committee_id)
    title = vp_committees.title_for(committee_id)
    shell.page_header("Plan", f"Plan {escape(title)}'s events from what the committee did before.")
else:
    shell.page_header("Plan", "Plan a committee's events from what it did before. Suggestions stay dashed until added.")

semesters_known = ordered_semesters(repo.load_bundle().terms)


def _season_year(name: str) -> tuple[int, int]:
    match = re.match(r"^\s*(spring|summer|fall|winter)\s+(\d{4})", name or "", re.I)
    if not match:
        return (9999, 0)
    return int(match.group(2)), {"spring": 1, "summer": 2, "fall": 3, "winter": 0}[match.group(1).lower()]


def _semester_options() -> tuple[list[str], str]:
    """Semesters worth planning: this one, the next few, and any the treasurer set up that haven't ended."""
    season = "Spring" if TODAY.month <= 4 else "Summer" if TODAY.month <= 7 else "Fall"
    this = f"{season} {TODAY.year}"
    first = plan.next_semester_name(this) or this
    names = [this, first]
    for _ in range(2):
        names.append(plan.next_semester_name(names[-1]) or names[-1])
    terms = repo.load_bundle().terms
    for name in semesters_known:
        window = date_range_for_semester(terms, name)
        if window is not None and pd.Timestamp(window[1]).date() >= TODAY:
            names.append(name)
    return sorted(dict.fromkeys(names), key=_season_year), first


semester_options, default_semester = _semester_options()
semester_column, committee_column, _spacer = st.columns([2, 2, 2])
with semester_column:
    semester = st.selectbox("Semester to plan", semester_options, index=semester_options.index(default_semester),
                            key="event_plan_semester")
if not scoped:
    with committee_column:
        choices = {c.title: int(c.budget_ids[0]) for c in vp_committees.VP_COMMITTEES}
        chosen = st.selectbox("Committee", list(choices), index=list(choices).index("Membership")
                              if "Membership" in choices else 0, key="event_plan_committee")
    committee_id = choices[chosen]
    title = chosen

allowed = (int(committee_id),)
line_ids = vp_committees.budget_ids_for(committee_id)
line_names = [committee_name(c) for c in line_ids]

bundle = repo.load_bundle()
known_window = date_range_for_semester(bundle.terms, semester)
window = (pd.Timestamp(known_window[0]).date(), pd.Timestamp(known_window[1]).date()) if known_window is not None \
    else event_ideas.guess_window(semester)
if window is None:
    shell.empty_state("Can't tell the dates of this semester", f"'{semester}' isn't named like 'Spring 2027'.")
    st.stop()

if identity.read_only:
    auth.read_only_notice(identity)

# --- Data: this committee's own history only --------------------------------------

all_events = repo.load_events()
try:
    links = repo.load_event_links()
except Exception:  # noqa: BLE001 - no links table yet: costs are simply unknown
    links = pd.DataFrame(columns=["transaction_id", "event_id", "status", "confidence"])
transactions = bundle.transactions
if transactions is not None and not transactions.empty:
    transactions = transactions[pd.to_numeric(transactions["budget_category"], errors="coerce").isin(line_ids)]
my_events = all_events[all_events["committee_id"].isin(line_ids)] if not all_events.empty else all_events


def _load(loader, *args):
    """Saved rows, or None where this deployment can't store them yet."""
    try:
        return loader(*args)
    except Exception:  # noqa: BLE001 - a missing table is a deployment state, not an error
        return None


def _profiles() -> list:
    """What each kind of event has looked like. Cached per session until the history changes."""
    stamp = (int(committee_id), len(my_events), len(links), len(transactions),
             round(float(pd.to_numeric(transactions["amount"], errors="coerce").sum()), 2) if len(transactions) else 0.0)
    cached = st.session_state.get("_event_plan_profiles")
    if cached and cached[0] == stamp:
        return cached[1]
    found = recommender.build_profiles(my_events, links, transactions, bundle.terms, int(committee_id), today=TODAY)
    st.session_state["_event_plan_profiles"] = (stamp, found)
    return found


def _budget_for(name: str) -> float:
    try:
        summary = budget_domain.budget_vs_actual(bundle.transactions, bundle.budgets, bundle.terms, name)
        return float(vp_metrics.rollup(summary, line_names)["budget"] or 0.0)
    except Exception:  # noqa: BLE001 - a semester with no terms row has no budget
        return 0.0


def _fallback_budget(name: str) -> tuple[str, float] | None:
    """The committee's latest budget for the same season, else its latest of any term (earlier than `name`)."""
    year, season = _season_year(name)
    earlier = [n for n in semesters_known if _season_year(n) < (year, season)]
    figures = [(n, _budget_for(n)) for n in sorted(earlier, key=_season_year, reverse=True)]
    figures = [(n, b) for n, b in figures if b > 0]
    same = [f for f in figures if _season_year(f[0])[1] == season]
    return (same or figures or [None])[0]


def _blank(value) -> bool:
    return value is None or (isinstance(value, float) and pd.isna(value))


def _text(value) -> str:
    return "" if _blank(value) else str(value)


def _whole(amount: float) -> str:
    return f"{'-' if amount < 0 else ''}${abs(amount):,.0f}"


def _fmt(day: date) -> str:
    return f"{day:%a %b} {day.day}"


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


if _load(repo.load_planned_events, allowed, semester) is None:
    shell.notify("info", "Event plans can't be saved on this site yet. The treasurer has to switch the feature on first.")
    st.stop()

profiles = _profiles()
club_term = pd.DataFrame()
if not all_events.empty:
    days = pd.to_datetime(all_events["event_date"], errors="coerce").dt.date
    club_term = all_events[days.map(lambda d: d is not None and not pd.isna(d) and window[0] <= d <= window[1])].copy()
    club_term["day"] = days[club_term.index]

budget = _budget_for(semester)
fallback = _fallback_budget(semester) if budget <= 0 else None
SHARE_KEY = f"event_plan_share_{committee_id}_{semester}"
ASSUMED_KEY = f"event_plan_assumed_{committee_id}_{semester}"
EDITS = f"event_plan_edits_{committee_id}_{semester}"
color = committee_charts.committee_color(committee_id)
S = types.SimpleNamespace()  # what the planner fragment re-reads on every run (see _sync)


def _explainer():
    """The optional 'Explain this' helper, only when it exists and has a key to use."""
    try:
        module = importlib.import_module("ais_fmd.domain.event_explain")
        return module if module.available() else None
    except Exception:  # noqa: BLE001 - no module, no key: the button simply isn't there
        return None


def _rerun_fragment() -> None:
    """Redraw just the planner; on a plain run (tests, first load) redraw the page."""
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


# --- What a suggestion knows about itself (W2 adds these; fall back so the page works without them) ----------


def _prof(rec, name: str, default=None):
    value = getattr(rec, name, None)
    if value is None:
        value = getattr(getattr(rec, "profile", None), name, None)
    return default if value is None else value


def _no_cost(rec) -> bool:
    return rec.estimated_cost <= 0 or bool(getattr(rec, "excluded_from_total", False))


def _happens(rec) -> str:
    level = _prof(rec, "happens_level")
    if level in ("reliable", "occasional", "rare"):
        return level
    profile = getattr(rec, "profile", None)
    seen = getattr(profile, "occurrences", None)
    if seen is None:
        return "reliable"
    return "reliable" if seen >= 5 else "occasional" if seen >= 3 else "rare"


def _cost_level(rec) -> str:
    level = _prof(rec, "cost_level")
    if level in ("solid", "rough", "none"):
        return level
    return "none" if _no_cost(rec) else "rough"


def _clock12(text: str | None) -> str | None:
    match = re.match(r"^\s*(\d{1,2}):(\d{2})", text or "")
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def _when(rec) -> str:
    said = _prof(rec, "when_text")
    if said:
        return str(said)
    clock = _clock12(rec.start_time)
    return f"usually {rec.event_date:%A}s" + (f" around {clock}" if clock else "")


def _happens_line(rec) -> str:
    return f"Happens: {_happens(rec)} · {_when(rec)}"


def _cost_line(rec) -> str:
    level = _cost_level(rec)
    if level == "none":
        return "Cost: not known yet — set one"
    low, high = _prof(rec, "cost_low"), _prof(rec, "cost_high")
    count = _prof(rec, "costed_events")
    if low and high and float(high) > 0:
        span = f"usually {_whole(float(low))}–{_whole(float(high))}"
    else:
        span = f"about {_whole(rec.estimated_cost)}"
    return f"Cost: {level} · {span}" + (f" (from {_plural(int(count), 'past event')})" if count else "")


def _evidence_lines(rec) -> list[str]:
    lines = []
    for row in _prof(rec, "evidence_rows", ()) or ():
        try:
            when, name, people, linked, confirmed = row
        except (TypeError, ValueError):
            continue
        day = pd.to_datetime(when, errors="coerce")
        bits = [_fmt(day.date()) if pd.notna(day) else str(when), str(name)]
        if people:
            bits.append(f"{int(people)} people")
        if confirmed:
            bits.append(f"{_whole(float(confirmed))} confirmed")
        elif linked:
            bits.append(f"{_whole(float(linked))} linked, not confirmed")
        else:
            bits.append("no spending linked")
        lines.append(" · ".join(bits))
    return lines


# --- Reading the plan, the suggestions and the budget fresh -------------------------------------


def _edited(rec):
    edit = st.session_state.get(EDITS, {}).get(rec.key, {})
    changes = {}
    if "attendance" in edit:
        changes["expected_attendance"] = int(edit["attendance"])
    if "per_head" in edit:
        changes["per_head_cost"] = float(edit["per_head"])
    if "fixed" in edit:
        changes["fixed_cost"] = float(edit["fixed"])
    if edit.get("date"):
        moved = date.fromisoformat(edit["date"])
        if window[0] <= moved <= window[1]:
            changes["event_date"] = moved
    if not changes:
        return rec
    new = dataclasses.replace(rec, **changes)
    if any(k in edit for k in ("attendance", "per_head", "fixed")) and new.estimated_cost > 0 \
            and any(f.name == "excluded_from_total" for f in dataclasses.fields(new)):
        new = dataclasses.replace(new, excluded_from_total=False)  # the VP gave it a cost
    return new


def _games_frame() -> pd.DataFrame:
    saved = _load(repo.load_game_schedule, semester)
    return saved if saved is not None else pd.DataFrame()


def _games_list() -> list[dict]:
    """The semester's games as the recommender takes them: {date | None, opponent, venue}."""
    frame = _games_frame()
    if frame.empty:
        return []
    out = []
    for row in frame.to_dict("records"):
        when = pd.to_datetime(row.get("game_date"), errors="coerce")
        out.append({"date": when.date() if pd.notna(when) else None, "opponent": row.get("opponent"),
                    "venue": row.get("venue")})
    return out


def _sync() -> None:
    planned = _load(repo.load_planned_events, allowed, semester)
    S.planned = planned if planned is not None else pd.DataFrame()
    S.rows = [] if S.planned.empty else [
        {k: (None if _blank(v) else v) for k, v in row.items()} for row in S.planned.to_dict("records")]
    S.planned_cost = float(sum(float(r.get("estimated_cost") or 0) for r in S.rows))
    settings = _load(repo.load_event_plan_settings, int(committee_id), semester) or {}
    S.saved_share = float(settings.get("budget_share", DEFAULT_SHARE))
    S.dismissed = {str(k) for k in settings.get("dismissed_keys") or []}
    S.share = float(st.session_state.get(SHARE_KEY, round(S.saved_share * 100))) / 100
    if budget > 0:
        S.planning_budget = budget
    else:
        S.planning_budget = float(st.session_state.get(ASSUMED_KEY, float(fallback[1]) if fallback else 0.0))
    show_one_offs = bool(st.session_state.get(f"event_plan_one_offs_{committee_id}", False))
    show_free = bool(st.session_state.get(f"event_plan_free_{committee_id}", False))
    accepted = inspect.signature(recommender.recommend).parameters
    extra = {"include_one_offs": show_one_offs} if "include_one_offs" in accepted else {}
    if "include_free" in accepted:
        extra["include_free"] = show_free
    S.games = _games_list()
    if "games" in accepted:
        extra["games"] = S.games
    recs: list = []
    if profiles:
        recs = recommender.recommend(
            profiles, semester, window,
            planned=S.planned if not S.planned.empty else None,
            dismissed=frozenset(S.dismissed),
            club_events=club_term if not club_term.empty else None,
            **extra,
        )
    recs = [_edited(r) for r in recs]
    S.fit = recommender.fit_to_budget(recs, S.planning_budget, S.share, planned_cost=S.planned_cost)
    S.recs = sorted(S.fit.recommendations or recs, key=lambda r: (r.event_date, r.title))
    S.by_key = {r.key: r for r in S.recs}
    S.explainer = _explainer()
    st.session_state["_event_plan_ctx"] = {"rows": S.rows, "by_key": S.by_key}


def _wk(key: str) -> str:
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:10]


def _dot() -> str:
    t = theme.tokens()
    return (f'<span aria-hidden="true" style="display:inline-block;width:8px;height:8px;border-radius:50%;'
            f'background:{t.WARNING};margin-right:5px"></span>')


# --- Doing things: save, undo, announce --------------------------------------------------------


def _say(text: str, *, toast: bool = True) -> None:
    if toast:
        st.toast(shell.money_safe(text))
    st.session_state[ANNOUNCE_KEY] = text


def _set_undo(kind: str, label: str, **data) -> None:
    st.session_state[UNDO_KEY] = {"kind": kind, "label": label, **data}


_ROW_FIELDS = ("event_date", "title", "kind", "estimated_cost", "expected_attendance", "start_time", "end_time",
               "location", "fixed_cost", "per_head_cost", "source", "suggestion_key", "note")


def _row_snapshot(row: dict) -> dict:
    snap = {k: row.get(k) for k in _ROW_FIELDS}
    if snap.get("event_date") is not None:
        snap["event_date"] = str(snap["event_date"])[:10]
    return snap


def _save_settings(new_dismissed: set[str]) -> bool:
    share = float(st.session_state.get(SHARE_KEY, round(S.saved_share * 100))) / 100
    result = repo.save_event_plan_settings(
        int(committee_id), semester, {"budget_share": share, "dismissed_keys": sorted(new_dismissed)}, allowed, identity.email)
    if result.error:
        shell.notify("warning", result.error)
        return False
    return True


def _save_share() -> None:
    fresh = _load(repo.load_event_plan_settings, int(committee_id), semester) or {}
    result = repo.save_event_plan_settings(
        int(committee_id), semester,
        {"budget_share": st.session_state[SHARE_KEY] / 100, "dismissed_keys": list(fresh.get("dismissed_keys") or [])},
        allowed, identity.email,
    )
    if result.error:
        st.toast(result.error)


def _pick_many(recs: list, label: str) -> int:
    """Add suggestions to the plan; remember how to take them back. Returns how many were added."""
    before = {r.key: dict(st.session_state.get(EDITS, {}).get(r.key, {})) for r in recs}
    pids = []
    for rec in recs:
        result, pid = repo.save_planned_event(int(committee_id), semester, rec.as_planned_event(), allowed, identity.email)
        if result.error:
            shell.notify("warning", result.error)
            break
        pids.append(pid)
        st.session_state.get(EDITS, {}).pop(rec.key, None)
    if pids:
        _set_undo("added", label, pids=pids, edits=before)
    return len(pids)


def _undo() -> None:
    undo = st.session_state.pop(UNDO_KEY, None)
    if not undo:
        return
    kind, ok = undo["kind"], True
    if kind == "revert":
        result, _ = repo.save_planned_event(
            int(committee_id), semester, {"planned_event_id": undo["pid"], **undo["fields"]}, allowed, identity.email)
        ok = not result.error
    elif kind == "ghost":
        edit = st.session_state.setdefault(EDITS, {}).setdefault(undo["key"], {})
        if undo["prev"]:
            edit["date"] = undo["prev"]
        else:
            edit.pop("date", None)
    elif kind == "added":
        for pid in undo["pids"]:
            ok = not repo.delete_planned_event(int(pid), allowed, identity.email).error and ok
        st.session_state.setdefault(EDITS, {}).update(undo.get("edits", {}))
    elif kind == "deleted":
        result, _ = repo.save_planned_event(int(committee_id), semester, undo["row"], allowed, identity.email)
        ok = not result.error
    elif kind == "skipped":
        ok = _save_settings(set(undo["before"]))
    if ok:
        _say(f"Undid: {undo['label']}.")
    else:
        shell.notify("warning", "Couldn't undo that.")
    _rerun_fragment()


def _move(event: cal.CalendarEvent) -> None:
    kind, _, ref = (event.id or "").partition(":")
    if event.date is None or not window[0] <= event.date <= window[1]:
        _say(f"That day isn't in {semester} ({_fmt(window[0])} to {_fmt(window[1])}).")
        return
    if kind == "s" and ref in S.by_key:
        rec = S.by_key[ref]
        if rec.event_date == event.date:
            return
        prev = st.session_state.get(EDITS, {}).get(ref, {}).get("date")
        st.session_state.setdefault(EDITS, {}).setdefault(ref, {})["date"] = event.date.isoformat()
        _set_undo("ghost", f"moved the {rec.title} suggestion", key=ref, prev=prev)
        _say(f"Moved the suggestion to {_fmt(event.date)} — not in your plan until you add it")
        _rerun_fragment()
    if kind == "p":
        row = next((r for r in S.rows if str(r["planned_event_id"]) == ref), None)
        if row is None or str(row.get("event_date"))[:10] == event.date.isoformat():
            return
        result, _ = repo.save_planned_event(
            int(committee_id), semester, {"planned_event_id": int(ref), "event_date": event.date.isoformat()},
            allowed, identity.email)
        if result.error:
            shell.notify("warning", result.error)
            return
        _set_undo("revert", f"moved {row['title']}", pid=int(ref), fields={"event_date": str(row.get("event_date"))[:10]})
        _say(f"Moved {row['title']} to {_fmt(event.date)}.")
        _rerun_fragment()


def _from_calendar(event: cal.CalendarEvent):
    """Act on what happened on the calendar; return a dialog to open, if any."""
    kind, _, ref = (event.id or "").partition(":")
    if event.type == "add":
        return ("new", event.date.isoformat()) if can_edit and event.date else None
    if event.type == "open":
        if kind == "p":
            return ("planned", ref)
        return ("suggested", ref) if kind == "s" and ref in S.by_key else None
    if not can_edit:
        return None
    if event.type == "move":
        _move(event)
    elif event.type == "pick" and kind == "s" and ref in S.by_key:
        rec = S.by_key[ref]
        if _pick_many([rec], f"added {rec.title}"):
            _say(f"Added {rec.title} to your plan.")
            _rerun_fragment()
    return None


def _skip(recs: list, label: str) -> None:
    before = sorted(S.dismissed)
    if _save_settings(S.dismissed | {r.key for r in recs}):
        _set_undo("skipped", label, before=before)
        _say(f"Skipped {label.removeprefix('skipped ')}. Undo last change brings it back.")
        _rerun_fragment()


# --- The top: one sentence, one bar -----------------------------------------------------------


def _bar_markup(fit, assumed: bool) -> str:
    t = theme.tokens()
    planned, target, total = fit.planned, fit.target, fit.budget
    over_target = planned > target + 0.005
    over_budget = planned > total + 0.005
    scale = max(total, planned, 1.0)
    room = max(target - planned, 0.0)
    keep = max(total - max(target, planned), 0.0)
    pct = lambda amount: max(0.0, min(100.0, amount / scale * 100))  # noqa: E731

    def seg(width: float, text: str, style: str) -> str:
        if width <= 0:
            return ""
        return (f'<div style="width:{width:.2f}%;display:flex;align-items:center;padding:0 8px;min-width:0;'
                f'font-size:.78rem;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;'
                f'position:relative;{style}"><span style="position:relative;z-index:1;overflow:hidden;'
                f'text-overflow:ellipsis">{text}</span></div>')

    fits = ""
    if fit.suggested > 0 and room > 0:
        share_of_room = min(fit.suggested / room, 1.0) * 100
        fits = (f'<div aria-hidden="true" style="position:absolute;left:0;top:0;bottom:0;width:{share_of_room:.1f}%;'
                f'background:{t.ACCENT_TINT};border-right:2px dashed {t.ACCENT}"></div>')
    bar = (
        seg(pct(planned), f"Planned {_whole(planned)}", f"background:{t.ACCENT};color:{t.ON_INK}")
        + seg(pct(room), f"Room to add {_whole(room)}", f"background:{t.SUBTLE};color:{t.INK}") .replace(
            "position:relative;background:", "position:relative;background:", 1).replace(
            '<span style="position:relative', f'{fits}<span style="position:relative', 1)
        + seg(pct(keep), f"Keep free {_whole(keep)}", f"background:{t.CARD};color:{t.INK_SOFT};border:1px solid {t.GRID}")
    )
    tick_at = pct(target)
    shift = "0" if tick_at < 12 else "-100%" if tick_at > 88 else "-50%"
    tick_label = f"Target {fit.share:.0%}" + (" · budget assumed" if assumed else "")
    words = ""
    if over_budget:
        words = f"Over the whole budget by {_whole(planned - total)}."
    elif over_target:
        words = f"Over target by {_whole(planned - target)}."
    aria = (f"Budget bar{', budget assumed' if assumed else ''}. Planned {_whole(planned)}, room to add "
            f"{_whole(room)}, keep free {_whole(keep)}, of a {_whole(total)} budget. Target {fit.share:.0%} is "
            f"{_whole(target)}. Suggestions that fit: {_whole(fit.suggested)}. {words}")
    over_html = (f'<div style="color:{t.WARNING};font-weight:700;font-size:.85rem;margin-top:4px">'
                 f'{escape(words)} Move or skip something, or raise the budget.</div>') if words else ""
    return (
        f'<div style="position:relative;padding-top:20px;margin-top:6px">'
        f'<div style="position:absolute;top:0;left:{tick_at:.2f}%;transform:translateX({shift});font-size:.75rem;'
        f'font-weight:600;color:{t.INK};white-space:nowrap">{escape(tick_label)}</div>'
        f'<div role="img" aria-label="{escape(aria, quote=True)}" style="display:flex;height:30px;border-radius:8px;'
        f'overflow:hidden;background:{t.SUBTLE}">{bar}</div>'
        f'<div aria-hidden="true" style="position:absolute;left:{tick_at:.2f}%;top:14px;height:42px;'
        f'border-left:2px solid {t.INK}"></div></div>{over_html}'
    )


def _top() -> None:
    fit = S.fit
    own = "your" if scoped else "the"
    assumed = budget <= 0
    lead = f"We suggested {semester} from {'your committee' if scoped else title}'s past semesters. "
    lead += "Add, move or skip each one."
    if S.planning_budget > 0:
        lead += f" {_whole(fit.planned)} of {own} {_whole(fit.target)} planned so far" + (
            f", against an assumed budget of {_whole(S.planning_budget)}." if assumed else ".")
    else:
        lead += " Open Budget settings and type a budget to see how much fits."
    with shell.card("event-plan-fit", order=1):
        shell.say(f"**{lead}**")
        if S.planning_budget > 0:
            shell.html(_bar_markup(fit, assumed))
            if not assumed:
                where = f"Budget {_whole(fit.budget)} for {semester}"
            elif fallback and abs(S.planning_budget - float(fallback[1])) < 0.005:
                where = f"Budget {_whole(fit.budget)}, assumed from {fallback[0]} (not set for {semester} yet)"
            else:
                where = f"Budget {_whole(fit.budget)}, assumed (the figure you typed, not saved)"
            shell.say(
                f"{where} · Target {fit.share:.0%} = {_whole(fit.target)} · Planned {_whole(fit.planned)} · "
                f"Suggestions that fit {_whole(fit.suggested)} · "
                + ("Over target by " + _whole(fit.planned - fit.target) if fit.planned > fit.target + 0.005
                   else "Still to plan " + _whole(max(fit.remaining, 0))),
                caption=True)
        planned_missing = sum(1 for r in S.rows if float(r.get("estimated_cost") or 0) <= 0)
        suggested_missing = sum(1 for r in S.recs if _no_cost(r))
        notes = []
        if planned_missing:
            notes.append(f"{_plural(planned_missing, 'planned event')} "
                         f"{'has' if planned_missing == 1 else 'have'} no cost yet, so the planned total is low.")
        if suggested_missing:
            notes.append(f"{_plural(suggested_missing, 'suggestion')} with no cost yet "
                         f"{'is' if suggested_missing == 1 else 'are'} left out of these figures.")
        if notes:
            shell.html(f'<div style="font-size:.85rem;color:{theme.tokens().INK_SOFT}">{_dot()}{escape(" ".join(notes))}</div>')
        with st.expander("Budget settings", expanded=S.planning_budget <= 0 and budget <= 0):
            if budget > 0:
                shell.say(f"{escape(title)}'s budget for {semester} is {format_currency(budget)}, set by the treasurer.",
                          caption=True)
            else:
                st.number_input(
                    "Budget to plan against (not saved)", min_value=0.0, max_value=1_000_000.0, step=100.0, format="%.2f",
                    value=float(fallback[1]) if fallback else 0.0, key=ASSUMED_KEY,
                    help="Just for planning here. It isn't saved as a budget.")
            st.slider(
                "Share of budget for planned events", min_value=0, max_value=100, step=5, format="%d%%",
                value=int(round(S.saved_share * 100)), key=SHARE_KEY, on_change=_save_share, disabled=not can_edit,
                help="The rest is left as wiggle room for charges nobody planned.",
            )
            default = abs(S.share - DEFAULT_SHARE) < 0.001
            shell.say(f"Share: {S.share:.0%}" + (" (default)" if default else f" (the default is {DEFAULT_SHARE:.0%})"),
                      caption=True)


# --- The calendar column ------------------------------------------------------------------------


def _meta(cost_text: str, people, over: bool = False) -> str:
    bits = (["Over budget"] if over else []) + [cost_text] + ([f"~{int(people)} people"] if people else [])
    return " · ".join(bits)


def _detail(cost_text: str, people) -> str:
    return cost_text + (f", about {int(people)} people" if people else "")


def _items() -> list[cal.CalendarItem]:
    items = []
    for row in S.rows:
        day = pd.to_datetime(row.get("event_date"), errors="coerce")
        if pd.isna(day):
            continue
        cost = float(row.get("estimated_cost") or 0)
        text = _whole(cost) if cost > 0 else "No cost yet"
        people = row.get("expected_attendance")
        items.append(cal.CalendarItem(
            id=f"p:{int(row['planned_event_id'])}", date=day.date(), title=str(row["title"]), meta=_meta(text, people),
            color=color, state=cal.PLANNED, warn=cost <= 0, detail=_detail(text.lower() if cost <= 0 else text, people),
            tip=f"Planned: {row['title']}. Drag to move, click to edit."))
    for rec in S.recs:
        nocost = _no_cost(rec)
        text = "No cost yet" if nocost else _whole(rec.estimated_cost)
        items.append(cal.CalendarItem(
            id=f"s:{rec.key}", date=rec.event_date, title=rec.title,
            meta=_meta(text, rec.expected_attendance, not rec.within_budget), warn=nocost,
            detail=_detail(text.lower() if nocost else text, rec.expected_attendance),
            color=color, state=cal.SUGGESTED if rec.within_budget else cal.SUGGESTED_OVER,
            tip=f"Suggestion, not planned yet: {rec.reason}"))
    for event in club_term.itertuples():
        items.append(cal.CalendarItem(
            id=f"c:{event.event_id}", date=event.day, title=str(event.title),
            meta=str(event.start_time) if isinstance(event.start_time, str) else "",
            color=committee_charts.committee_color(int(event.committee_id) if pd.notna(event.committee_id) else None),
            state=cal.CLUB, tip=f"On the club calendar: {event.title}"))
    return items


def _hint_row() -> None:
    if not can_edit:
        return
    hint, hide, undo = st.columns([4, 1.1, 1.6], vertical_alignment="center")
    if not st.session_state.get(HINT_KEY):
        hint.caption("Drag to move · click to edit · + to add · Alt+arrows move with the keyboard")
        if hide.button("Hide tip", key="event_plan_hint_hide", type="tertiary"):
            st.session_state[HINT_KEY] = True
            _rerun_fragment()
    pending = st.session_state.get(UNDO_KEY)
    if undo.button("Undo last change", key="event_plan_undo_btn", icon=":material/undo:", disabled=not pending,
                   help=f"Undo: {pending['label']}" if pending else "Nothing to undo yet.", width="stretch"):
        _undo()


def _plan_list() -> object:
    to_open = None
    missing = sum(1 for r in S.rows if float(r.get("estimated_cost") or 0) <= 0)
    head_left, head_right = st.columns([3, 1], vertical_alignment="center")
    head_left.markdown(f"#### Your plan · {_plural(len(S.rows), 'event')}, "
                       f"{format_currency(S.planned_cost)}".replace("$", "\\$"))
    if can_edit and head_right.button("Add event", icon=":material/add:", key="event_plan_new"):
        to_open = ("new", None)
    if missing:
        shell.html(f'<div style="font-size:.85rem;color:{theme.tokens().INK_SOFT}">{_dot()}'
                   f'{_plural(missing, "event")} {"has" if missing == 1 else "have"} no cost yet, '
                   f'so this total is low.</div>')
    if not S.rows:
        shell.say(f"Nothing planned for {semester} yet. Add from the suggestions, or add an event by hand.", caption=True)
    for row in sorted(S.rows, key=lambda r: (_text(r.get("event_date")) or "9999", str(r["title"]))):
        day = pd.to_datetime(row.get("event_date"), errors="coerce")
        cost = float(row.get("estimated_cost") or 0)
        cells = st.columns([3, 1.4, 1.1, 1.3, 0.9], vertical_alignment="center")
        cells[0].markdown(f"**{escape(str(row['title']))}**" + (" · from suggestions" if row.get("source") == "suggested" else ""))
        cells[1].caption(_fmt(day.date()) if pd.notna(day) else "Not dated yet")
        cells[2].caption(f"~{int(row['expected_attendance'])} people" if row.get("expected_attendance") else "")
        if cost > 0:
            cells[3].caption(format_currency(cost).replace("$", "\\$"))
        else:
            with cells[3]:
                shell.html(f'<span style="font-size:.85rem;color:{theme.tokens().INK_SOFT}">{_dot()}No cost yet</span>')
        if cells[4].button("Edit" if can_edit else "View", key=f"event_plan_edit_{row['planned_event_id']}"):
            to_open = ("planned", str(row["planned_event_id"]))
    return to_open


# --- The suggestions column ---------------------------------------------------------------------


def _instance(rec, wk: str, *, buttons: bool) -> None:
    """One dated suggestion: its own inputs (and, in a group, its own buttons)."""
    tba = bool(getattr(rec, "date_tba", False))
    st.caption((f"**{rec.title}** · " if rec.kind in event_ideas.GAME_KINDS else "")
               + f"**{'Date TBA' if tba else _fmt(rec.event_date)}**"
               + (f" · {rec.start_time}" if rec.start_time else "") + (f" · {rec.location}" if rec.location else ""))
    shell.say(escape(rec.reason), caption=True)
    a, b, c = st.columns(3)
    a.number_input("People", min_value=0, max_value=5000, step=5, value=int(rec.expected_attendance or 0),
                   key=f"event_plan_people_{wk}", on_change=_set_edit,
                   args=(rec.key, "attendance", f"event_plan_people_{wk}"), disabled=not can_edit)
    b.number_input("$ per person", min_value=0.0, max_value=1000.0, step=0.5, format="%.2f",
                   value=float(rec.per_head_cost), key=f"event_plan_head_{wk}", on_change=_set_edit,
                   args=(rec.key, "per_head", f"event_plan_head_{wk}"), disabled=not can_edit)
    c.number_input("Fixed $", min_value=0.0, max_value=50_000.0, step=5.0, format="%.2f",
                   value=float(rec.fixed_cost), key=f"event_plan_fixed_{wk}", on_change=_set_edit,
                   args=(rec.key, "fixed", f"event_plan_fixed_{wk}"), disabled=not can_edit)
    shell.say("**No cost yet**" if _no_cost(rec) else f"**About {format_currency(rec.estimated_cost)}**", caption=True)
    if buttons:
        add, skip = st.columns(2)
        if add.button("Add", key=f"event_plan_pick_{wk}", disabled=not can_edit, width="stretch"):
            if _pick_many([rec], f"added {rec.title}"):
                _say(f"Added {rec.title} to your plan.")
                _rerun_fragment()
        if skip.button("Skip", key=f"event_plan_skip_{wk}", disabled=not can_edit, width="stretch"):
            _skip([rec], f"skipped {rec.title}")


def _set_edit(key: str, field: str, widget: str) -> None:
    st.session_state.setdefault(EDITS, {}).setdefault(key, {})[field] = st.session_state[widget]


def _explain_block(rec) -> None:
    """'Explain this': only when the helper exists; the answer is cached per suggestion."""
    if S.explainer is None:
        return
    cache = st.session_state.setdefault(EXPLAINED_KEY, {})
    if st.button("Explain this", key=f"event_plan_explain_{_wk(rec.key)}", type="tertiary", icon=":material/help:"):
        with st.spinner("Working out why this was suggested..."):
            try:
                text = S.explainer.explain(rec, actor=identity.email, backend=repo.backend())
            except Exception:  # noqa: BLE001 - an explanation is a nicety, never an error page
                text = None
        if text:
            cache[rec.key] = str(text)
        else:
            st.caption("No explanation is available right now.")
    if cache.get(rec.key):
        shell.say(escape(cache[rec.key]), caption=True)


def _kind_card(kind: str, group: list, tag: str, tier: str) -> None:
    """One card per kind: dates, the two plain lines, Add and Skip on its face, the editing underneath."""
    group = sorted(group, key=lambda r: r.event_date)
    lead = group[0]
    t = theme.tokens()
    costed = [r for r in group if not _no_cost(r)]
    total = sum(r.estimated_cost for r in costed)
    chips = "".join(
        f'<span style="display:inline-block;margin:2px 4px 0 0;padding:1px 7px;border-radius:9px;'
        f'background:{t.SUBTLE};color:{t.INK_SOFT};font-size:.72rem">{"Date TBA" if getattr(r, "date_tba", False) else f"{r.event_date:%b} {r.event_date.day}"}</span>'
        for r in group)
    ok = all(r.within_budget for r in group)
    check = next((str(_prof(r, "check_reason")) for r in group if _prof(r, "check_reason")), None)
    line_style = f'font-size:.8rem;color:{t.INK_SOFT};margin-top:2px'
    with st.container(border=True):
        shell.html(
            f'<div style="display:flex;justify-content:space-between;gap:8px"><b>{escape(kind)}'
            f'{f" · {len(group)} this semester" if len(group) > 1 else ""}</b>'
            f'{shell.pill("fits" if ok else "over budget", "on track" if ok else "over")}</div>'
            f'<div>{chips}</div>'
            f'<div style="{line_style}">{escape(_happens_line(lead))}</div>'
            f'<div style="{line_style}">{escape(_cost_line(lead))}</div>'
            + (f'<div style="{line_style}">{shell.pill("Check this", "warn")} {escape(check)}</div>' if check else ""))
        if not costed:
            shell.html(f'<div style="{line_style}">{_dot()}No cost yet — left out of the totals</div>')
        else:
            left_out = len(group) - len(costed)
            shell.say(f"About {format_currency(total)}" + (" in all" if len(group) > 1 else "")
                      + (f" · {_plural(left_out, 'date')} with no cost yet left out" if left_out else ""), caption=True)
        wk = _wk(kind + "|" + tag)
        if len(group) == 1:
            add, skip = st.columns(2)
            rwk = _wk(lead.key)
            if add.button("Add", key=f"event_plan_pick_{rwk}", disabled=not can_edit, width="stretch", type="primary"):
                if _pick_many([lead], f"added {lead.title}"):
                    _say(f"Added {lead.title} to your plan.")
                    _rerun_fragment()
            if skip.button("Skip", key=f"event_plan_skip_{rwk}", disabled=not can_edit, width="stretch"):
                _skip([lead], f"skipped {lead.title}")
        elif can_edit:
            go, skip = st.columns(2) if tier != "rare" else (None, st.container())
            if go is not None and go.button(f"Add all {len(group)}", key=f"event_plan_group_{tag}_{_wk(kind)}",
                                            width="stretch"):
                added = _pick_many(group, f"added {len(group)} {kind} events")
                if added:
                    _say(f"Added {added} {kind} events to your plan.")
                    _rerun_fragment()
            if skip.button(f"Skip all {len(group)}", key=f"event_plan_groupskip_{tag}_{_wk(kind)}", width="stretch"):
                _skip(group, f"skipped {len(group)} {kind} events")
        _explain_block(lead)
        # Streamlit can't nest expanders, and the over-budget cards already sit in one.
        single = len(group) == 1
        evidence = _evidence_lines(lead)
        holder = (st.container() if tag == "over" else
                  st.expander("Dates, people and costs" if not _no_cost(lead) else "Set a cost",
                              expanded=_no_cost(lead) and single))
        with holder:
            for rec in group:
                _instance(rec, _wk(rec.key), buttons=not single)
        if evidence:
            with (st.container() if tag == "over" else st.expander("Evidence")):
                shell.html('<ul style="margin:0;padding-left:1.1rem;font-size:.82rem">'
                           + "".join(f"<li>{escape(line)}</li>" for line in evidence) + "</ul>")


def _by_kind(rows: list) -> list[tuple[str, list]]:
    groups: dict[str, list] = {}
    for rec in rows:
        groups.setdefault(rec.kind or rec.title, []).append(rec)
    return sorted(groups.items(), key=lambda kv: (-max(r.priority for r in kv[1]), kv[0]))


ADD_ALL = "event_plan_add_all_confirm"
TIERS = (("reliable", "Staples"), ("occasional", "Occasional"), ("rare", "Tried once or twice"))


def _bulk(fitting: list) -> tuple[list, str]:
    """What 'Add all that fit' adds, and one honest sentence about what it leaves out."""
    addable, no_cost, to_check, rare = [], 0, 0, 0
    for r in fitting:
        if _no_cost(r):
            no_cost += 1
        elif _prof(r, "check_reason"):
            to_check += 1
        elif _happens(r) == "rare":
            rare += 1
        else:
            addable.append(r)
    left = [f"{no_cost} with no cost"] if no_cost else []
    left += [f"{to_check} to check"] if to_check else []
    left += [f"{rare} tried once or twice"] if rare else []
    return addable, ("Leaves out " + " and ".join([", ".join(left[:-1]), left[-1]] if len(left) > 1 else left) + "."
                     if left else "")


_FETCH_PENDING = "event_plan_games_fetch"


def _save_games(rows: list[dict], what: str) -> bool:
    result = repo.save_game_schedule(semester, rows, identity.email)
    if result.error:
        shell.notify("warning", result.error)
        return False
    _say(what)
    return True


def _game_days() -> None:
    """The semester's games, which decide where tailgates and watch parties go. The treasurer fetches or fixes them."""
    football = game_schedule.is_football_semester(semester)
    frame = _games_frame()
    label = f"Game days · {len(frame)}" if len(frame) else "Game days"
    with st.expander(label, expanded=football and frame.empty):
        if not football:
            shell.say("No football in this semester, so no tailgates or watch parties are suggested.", caption=True)
            return
        if frame.empty:
            shell.say("No game schedule yet — ask the treasurer to fetch it." if not identity.can_write else
                      "No game schedule yet. Fetch it once with AI, or type the games in below.", caption=True)
        else:
            shown = pd.DataFrame({
                "Date": [(_fmt(d.date()) if pd.notna(d) else "Date TBA")
                         for d in pd.to_datetime(frame["game_date"], errors="coerce")],
                "Opponent": frame["opponent"],
                "Where": frame["venue"].map({"home": "Home", "away": "Away", "neutral": "Neutral site"}).fillna("Home")})
            st.dataframe(shown, hide_index=True, width="stretch")
            how = {"ai": "fetched with AI", "seed": "loaded with the sandbox data", "manual": "typed in"}
            sources = sorted({how.get(str(s), str(s)) for s in frame["source"]})
            fetched = pd.to_datetime(frame["fetched_at"], errors="coerce").max()
            shell.say(f"Tailgates go on home games and watch parties on away games. Schedule {' and '.join(sources)}"
                      + (f", {fetched:%b} {fetched.day}" if pd.notna(fetched) else "") + ".", caption=True)
        if not identity.can_write:
            return
        if st.button("Fetch with AI", key="event_plan_games_fetch_btn", disabled=identity.read_only,
                     help="One AI call that searches the web for the Gators football schedule. Replaces this list."):
            with st.spinner("Looking up the schedule"):
                found = game_schedule.fetch_schedule(semester, actor=identity.email, backend=repo.backend())
            if not found:
                shell.notify("info", "The AI schedule lookup isn't available here (or found nothing). "
                                     "Type the games in below instead.")
            elif _save_games([{"game_date": g["date"].isoformat() if g["date"] else None, "opponent": g["opponent"],
                               "venue": g["venue"], "sport": "football", "source": "ai"} for g in found],
                             f"Saved {_plural(len(found), 'game')} for {semester}."):
                _rerun_fragment()
        edit_frame = pd.DataFrame({
            "Date": pd.to_datetime(frame["game_date"], errors="coerce").dt.date if len(frame) else pd.Series([], dtype=object),
            "Opponent": frame["opponent"] if len(frame) else pd.Series([], dtype=str),
            "Where": frame["venue"] if len(frame) else pd.Series([], dtype=str)})
        shell.say("Fix or add games. Leave the date empty when it isn't announced yet.", caption=True)
        edited = st.data_editor(
            edit_frame, num_rows="dynamic", hide_index=True, width="stretch", key=f"event_plan_games_edit_{semester}",
            disabled=identity.read_only,
            column_config={
                "Date": st.column_config.DateColumn("Date", min_value=window[0], max_value=window[1]),
                "Opponent": st.column_config.TextColumn("Opponent", max_chars=60),
                "Where": st.column_config.SelectboxColumn("Where", options=["home", "away", "neutral"], default="home")})
        if st.button("Save games", key="event_plan_games_save", disabled=identity.read_only):
            rows = [{"game_date": None if pd.isna(r["Date"]) else pd.Timestamp(r["Date"]).date().isoformat(),
                     "opponent": r["Opponent"], "venue": r["Where"] if isinstance(r["Where"], str) else "home",
                     "sport": "football", "source": "manual"}
                    for r in edited.to_dict("records") if isinstance(r["Opponent"], str) and r["Opponent"].strip()]
            if _save_games(rows, f"Saved {_plural(len(rows), 'game')} for {semester}."):
                _rerun_fragment()


def _idea_list() -> None:
    """Membership only: ideas from the committee's idea sheet that were never done, each a manual add."""
    if int(committee_id) != 5:
        return
    season = semester.split(" ")[0].title()
    ideas = _load(repo.load_event_ideas, int(committee_id), season)
    if ideas is None or ideas.empty:
        return
    todo = ideas[~ideas["done"].astype(bool)]
    if todo.empty:
        return
    with st.expander(f"From your idea list ({len(todo)})"):
        shell.say("No cost yet — set one when you add it.", caption=True)
        for i, idea in enumerate(todo["idea"].tolist()):
            if st.button(f"Plan: {idea}", key=f"event_plan_idea_{_wk(idea)}_{i}", disabled=not can_edit, width="stretch"):
                st.session_state[OPEN_KEY] = ("new", f"idea:{idea}")
                _rerun_fragment()


def _suggestions() -> None:
    recs = S.recs
    _game_days()
    st.markdown(f"#### Suggestions · {len(recs)}")
    if not profiles:
        shell.say(
            f"{escape(title)} has no past events with a date to learn from yet, so there's nothing to suggest. "
            "You can still add events by hand: click a day on the calendar, or use Add event.", caption=True)
    elif not recs:
        shell.say("Every suggestion for this semester is planned or skipped.", caption=True)
    else:
        shell.say("From what this committee held before. Add or skip each one; open a card to change people or "
                  "costs and the budget follows.", caption=True)
    st.toggle("Show one-off ideas", key=f"event_plan_one_offs_{committee_id}",
              help="Things the committee did only once. Off by default.")
    free_count = sum(1 for p in profiles if getattr(p, "free_event", False))
    if free_count:
        st.toggle(f"Show free outings ({free_count})", key=f"event_plan_free_{committee_id}",
                  help="Things with no spending ever recorded, like a game outing. Off by default.")
    _idea_list()
    fitting = [r for r in recs if r.within_budget]
    addable, left_out = _bulk(fitting)
    bulk_total = sum(r.estimated_cost for r in addable)
    all_left, restore_right = st.columns(2)
    if all_left.button(f"Add all that fit ({len(addable)} · {format_currency(bulk_total)})", key="event_plan_add_all",
                       type="primary", disabled=not can_edit or not addable, width="stretch"):
        st.session_state[ADD_ALL] = True
    if restore_right.button(f"Restore skipped ({len(S.dismissed)})", key="event_plan_restore",
                            disabled=not can_edit or not S.dismissed, width="stretch"):
        before = sorted(S.dismissed)
        if _save_settings(set()):
            _set_undo("skipped", "restored the skipped suggestions", before=before)
            _rerun_fragment()
    if st.session_state.get(ADD_ALL):
        if not addable:
            st.session_state[ADD_ALL] = False
        else:
            shell.notify("warning", f"Adds {_plural(len(addable), 'event')}, {format_currency(bulk_total)}. "
                                    f"{left_out} Add them?".replace("  ", " "))
            yes, no = st.columns(2)
            if yes.button("Yes, add them", key="event_plan_add_all_yes", type="primary", width="stretch"):
                added = _pick_many(addable, f"added {len(addable)} suggestions")
                st.session_state[ADD_ALL] = False
                if added:
                    _say(f"Added {_plural(added, 'event')} to your plan.")
                _rerun_fragment()
            if no.button("Not now", key="event_plan_add_all_no", width="stretch"):
                st.session_state[ADD_ALL] = False
                _rerun_fragment()

    with st.container(height=760, border=False):
        tabs = st.tabs([label for _, label in TIERS])
        for (tier, label), tab in zip(TIERS, tabs):
            with tab:
                rows = [r for r in recs if _happens(r) == tier]
                if not rows:
                    shell.say("Nothing here.", caption=True)
                    continue
                ok_rows = [r for r in rows if r.within_budget]
                over = [r for r in rows if not r.within_budget]
                shell.say(f"{_plural(len(rows), 'suggestion')}"
                          + (" · no bulk add: these happened once or twice" if tier == "rare" else ""), caption=True)
                for kind, group in _by_kind(ok_rows):
                    _kind_card(kind, group, f"fit_{tier}", tier)
                if over:
                    with st.expander(f"Over the budget ({len(over)})"):
                        for kind, group in _by_kind(over):
                            _kind_card(kind, group, "over", tier)


# --- The editor dialog -----------------------------------------------------------------

_TIME = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")


def _clock(text: str) -> tuple[str | None, bool]:
    """(normalised 'HH:MM' or None, valid)."""
    if not text.strip():
        return None, True
    match = _TIME.match(text)
    return (f"{int(match.group(1)):02d}:{match.group(2)}", True) if match else (None, False)


def _refresh() -> None:
    """Redraw the open dialog; on a plain run (tests) redraw the page."""
    _rerun_fragment()


def _editor(mode: str, ref: str | None) -> None:
    """One form for every field of a planned event, a suggestion, or a new event."""
    ctx = st.session_state.get("_event_plan_ctx") or {"rows": [], "by_key": {}}
    rec = ctx["by_key"].get(ref) if mode == "suggested" else None
    row = next((r for r in ctx["rows"] if str(r["planned_event_id"]) == str(ref)), None) if mode == "planned" else None
    if mode == "suggested" and rec is None or mode == "planned" and row is None:
        shell.say("This event is no longer in the plan.", caption=True)
        return
    prefix = f"event_plan_dialog_{mode}_{_wk(str(ref))}_"
    if row is not None:
        start_day = pd.to_datetime(row.get("event_date"), errors="coerce")
        base = {"title": str(row["title"]), "day": start_day.date() if pd.notna(start_day) else None,
                "start": _text(row.get("start_time")), "end": _text(row.get("end_time")),
                "place": _text(row.get("location")), "people": int(row.get("expected_attendance") or 0),
                "fixed": float(row.get("fixed_cost") or 0), "head": float(row.get("per_head_cost") or 0),
                "note": _text(row.get("note"))}
        if not base["fixed"] and not base["head"] and row.get("estimated_cost"):
            base["fixed"] = float(row["estimated_cost"])  # an older row with only a total keeps that total
    elif rec is not None:
        base = {"title": rec.title, "day": rec.event_date, "start": rec.start_time or "", "end": "",
                "place": rec.location or "", "people": int(rec.expected_attendance or 0), "fixed": float(rec.fixed_cost),
                "head": float(rec.per_head_cost), "note": rec.reason[:event_ideas.MAX_NOTE]}
    else:
        idea = str(ref)[5:] if ref and str(ref).startswith("idea:") else ""
        pre = date.fromisoformat(ref) if ref and not idea else None
        base = {"title": idea[:event_ideas.MAX_TITLE], "day": pre or max(window[0], min(TODAY, window[1])), "start": "", "end": "", "place": "",
                "people": 0, "fixed": 0.0, "head": 0.0, "note": ""}

    if rec is not None:
        shell.say("A suggestion: it isn't in your plan until you add it. " + escape(rec.reason), caption=True)
    locked = not can_edit
    name = st.text_input("Event name", value=base["title"], max_chars=event_ideas.MAX_TITLE, key=prefix + "title",
                         disabled=locked)
    if base["day"] is None:
        shell.say("This event has no date yet. Pick one.", caption=True)
    day_value = base["day"] if base["day"] and window[0] <= base["day"] <= window[1] else window[0]
    when, begins, ends = st.columns([2, 1, 1])
    day = when.date_input("Date", value=day_value, min_value=window[0], max_value=window[1], key=prefix + "day",
                          disabled=locked)
    start_text = begins.text_input("Starts", value=base["start"], placeholder="18:30", key=prefix + "start",
                                   help="24-hour time, like 18:30. Leave empty if it isn't set.", disabled=locked)
    end_text = ends.text_input("Ends", value=base["end"], placeholder="20:00", key=prefix + "end", disabled=locked)
    place = st.text_input("Location", value=base["place"], max_chars=120, key=prefix + "place", disabled=locked)
    people_col, head_col, fixed_col = st.columns(3)
    people = people_col.number_input("People expected", min_value=0, max_value=5000, step=5, value=base["people"],
                                     key=prefix + "people", disabled=locked)
    per_head = head_col.number_input("$ per person", min_value=0.0, max_value=1000.0, step=0.5, format="%.2f",
                                     value=base["head"], key=prefix + "head", disabled=locked)
    fixed = fixed_col.number_input("Fixed $", min_value=0.0, max_value=event_ideas.MAX_COST, step=5.0, format="%.2f",
                                   value=base["fixed"], key=prefix + "fixed", disabled=locked)
    total = round(float(fixed) + float(per_head) * int(people), 2)
    shell.say(f"**Estimated cost: {format_currency(total)}** ({format_currency(fixed)} fixed + "
              f"{format_currency(per_head)} x {int(people)} people)")
    note = st.text_area("Note", value=base["note"], max_chars=event_ideas.MAX_NOTE, key=prefix + "note", disabled=locked)
    if locked:
        return

    confirm_key = prefix + "confirm_delete"
    if row is not None and st.session_state.get(confirm_key):
        shell.notify("warning", f"Delete {row['title']}? It was planned at "
                                f"{format_currency(float(row.get('estimated_cost') or 0))}. "
                                "Undo last change brings it back right after.")
        yes, keep, _ = st.columns([1.3, 1, 3])
        if yes.button("Yes", type="primary", key=prefix + "yes"):
            result = repo.delete_planned_event(int(row["planned_event_id"]), allowed, identity.email)
            if result.error:
                shell.notify("warning", result.error)
            else:
                _set_undo("deleted", f"deleted {row['title']}", row=_row_snapshot(row))
                _say(f"Deleted {row['title']}.")
                st.rerun()
        if keep.button("No", key=prefix + "keep"):
            st.session_state[confirm_key] = False
            _refresh()
        return

    save_col, cancel_col, delete_col = st.columns([1.4, 1, 1.4])
    label = {"planned": "Save changes", "suggested": "Add to plan", "new": "Add to plan"}[mode]
    if cancel_col.button("Cancel", key=prefix + "cancel"):
        st.rerun()
    if save_col.button(label, type="primary", key=prefix + "save"):
        start_clock, start_ok = _clock(start_text)
        end_clock, end_ok = _clock(end_text)
        if not (start_ok and end_ok):
            shell.notify("warning", "Times need to look like 18:30, or be left empty.")
            return
        frame = pd.DataFrame([{
            "title": name, "event_date": day, "estimated_cost": total, "expected_attendance": int(people),
            "note": note, "kind": row.get("kind") if row else (rec.kind if rec else None),
        }])
        cleaned, problems = event_ideas.clean_planned_events(frame, window, semester)
        if problems or not cleaned:
            for problem in dict.fromkeys(problems or ["Every event needs a name."]):
                shell.notify("warning", problem)
            return
        values = {**cleaned[0], "start_time": start_clock, "end_time": end_clock, "location": place.strip() or None,
                  "fixed_cost": round(float(fixed), 2), "per_head_cost": round(float(per_head), 2)}
        if row is not None:
            values["planned_event_id"] = int(row["planned_event_id"])
        elif rec is not None:
            values = {**rec.as_planned_event(), **values}
        else:
            values["source"] = "manual"
        result, new_id = repo.save_planned_event(int(committee_id), semester, values, allowed, identity.email)
        if result.error:
            shell.notify("warning", result.error)
            return
        if row is not None:
            _set_undo("revert", f"edited {row['title']}", pid=int(row["planned_event_id"]),
                      fields={k: v for k, v in _row_snapshot(row).items() if k not in ("source", "suggestion_key", "kind")})
        else:
            edits = {rec.key: dict(st.session_state.get(EDITS, {}).get(rec.key, {}))} if rec is not None else {}
            _set_undo("added", f"added {cleaned[0]['title']}", pids=[new_id], edits=edits)
        if rec is not None:
            st.session_state.get(EDITS, {}).pop(rec.key, None)
        _say(f"{'Saved' if row is not None else 'Added'} {cleaned[0]['title']}.")
        st.rerun()
    if row is not None and delete_col.button("Delete event", key=prefix + "delete"):
        st.session_state[confirm_key] = True
        _refresh()


@st.dialog("Edit event" if can_edit else "Event", width="medium", on_dismiss="rerun")
def _dialog_planned(ref):
    _editor("planned", ref)


@st.dialog("Suggested event", width="medium", on_dismiss="rerun")
def _dialog_suggested(ref):
    _editor("suggested", ref)


@st.dialog("Add an event", width="medium", on_dismiss="rerun")
def _dialog_new(ref):
    _editor("new", ref)


_DIALOGS = {"planned": _dialog_planned, "suggested": _dialog_suggested, "new": _dialog_new}


# --- The planner: one fragment ----------------------------------------------------------------


@st.fragment
def _planner() -> None:
    _sync()
    to_open = st.session_state.pop(OPEN_KEY, None)
    _top()

    shell.html('<span class="ais-plan-split" style="display:none"></span>')
    view = st.session_state.get(VIEW_KEY) or "calendar"
    shell.html(f'<span class="ais-plan-view" data-view="{escape(str(view))}" style="display:none"></span>')
    with st.container(key="event_plan_viewpick"):
        st.segmented_control(
            "Show", ["calendar", "suggestions"], default="calendar", key=VIEW_KEY, label_visibility="collapsed",
            format_func=lambda v: "Calendar" if v == "calendar" else f"Suggestions ({len(S.recs)})")

    calendar_column, suggestion_column = st.columns([3, 1.45], gap="medium")
    with calendar_column:
        with st.container(key="event_plan_main"):
            _hint_row()
            shell.html(cal.legend_markup())
            dated = [pd.to_datetime(r.get("event_date"), errors="coerce") for r in S.rows]
            first_days = [d.date() for d in dated if pd.notna(d)] + [r.event_date for r in S.recs]
            start = min(first_days) if first_days else (TODAY if window[0] <= TODAY <= window[1] else window[0])
            event = cal.plan_calendar(
                start, _items(), key=f"event_plan_cal_{committee_id}_{semester}", editable=can_edit,
                min_month=window[0], max_month=window[1], today=TODAY,
                announce=st.session_state.pop(ANNOUNCE_KEY, ""),
            )
            injected = st.session_state.pop(INJECT_KEY, None)
            if injected:
                event = cal.parse_trigger(injected)
            if event is not None:
                to_open = _from_calendar(event) or to_open
            shell.say(
                "Solid: your plan. Dashed: suggestions, not planned yet (+ adds one). Plain grey: already on the "
                "club calendar. " + ("Click an empty day to add an event." if can_edit
                                     else "Only the committee's VP edits the plan."),
                caption=True)
            to_open = _plan_list() or to_open
    with suggestion_column:
        with st.container(key="event_plan_side"):
            _suggestions()

    if to_open is not None:
        mode, ref = to_open
        _DIALOGS[mode](ref)


_planner()
