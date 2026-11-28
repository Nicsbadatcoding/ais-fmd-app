"""
Plan -- a VP plans next semester's events from what the committee did before
(2026-11-27).

Planning a semester used to start from a blank calendar and a list of past
event kinds. This page does the first pass for the VP: from every event the
committee has held and the purchases linked to them, `domain/event_recommender`
works out what usually happens when, how many people come and what each kind
costs (a fixed part plus a part per head). Those suggestions sit on the month
calendar greyed out, and nothing is planned until the VP picks it -- with the
button on its card, the + on its calendar chip, or "Add all that fit". From
then on it is an ordinary planned event: drag it to another day, click it to
edit every field, delete it (after being asked).

The money is held to a share of the committee's budget (80% unless the VP
moves it), so the rest is wiggle room for charges nobody planned. Suggestions
that don't fit are shown greyer and marked over budget rather than dropped:
the VP decides. Changing a suggestion's headcount or costs on its card
updates the budget bar straight away, in session only, until it is picked.
Dragging a ghost chip changes only the date it will have when picked.

Who plans what: a VP plans only their own committee (identity.committee_id),
and the money behind the suggestions is their own committee's transactions
only. The treasurer picks any VP committee; the president can look but not
change anything (`identity.read_only`; the repositories refuse them too).

Event kinds and cost history come from `domain/event_recommender.py`; saving
goes through `repositories.save_planned_event`, which changes only the fields
sent, so a drag sends just the new date.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import re
from datetime import date, timedelta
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
    shell.page_header("Plan", "Plan a committee's events from what it did before. Suggestions stay grey until picked.")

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


planned = _load(repo.load_planned_events, allowed, semester)
if planned is None:
    shell.notify("info", "Event plans can't be saved on this site yet. The treasurer has to switch the feature on first.")
    st.stop()
planned_rows = [] if planned.empty else [
    {k: (None if _blank(v) else v) for k, v in row.items()} for row in planned.to_dict("records")
]
planned_cost = float(sum(float(r.get("estimated_cost") or 0) for r in planned_rows))

settings = _load(repo.load_event_plan_settings, int(committee_id), semester) or {}
saved_share = float(settings.get("budget_share", DEFAULT_SHARE))
dismissed = {str(k) for k in settings.get("dismissed_keys") or []}

# --- Budget and share ---------------------------------------------------------------

budget = _budget_for(semester)
SHARE_KEY = f"event_plan_share_{committee_id}_{semester}"


def _save_share() -> None:
    fresh = _load(repo.load_event_plan_settings, int(committee_id), semester) or {}
    result = repo.save_event_plan_settings(
        int(committee_id), semester,
        {"budget_share": st.session_state[SHARE_KEY] / 100, "dismissed_keys": list(fresh.get("dismissed_keys") or [])},
        allowed, identity.email,
    )
    if result.error:
        st.toast(result.error)


shell.section_header("Budget", "")
with shell.card("event-plan-budget", order=1):
    budget_column, share_column = st.columns([2, 3], gap="large", vertical_alignment="center")
    with budget_column:
        if budget > 0:
            shell.say(f"**{escape(title)}'s budget for {semester}:** {format_currency(budget)}")
            planning_budget = budget
        else:
            fallback = _fallback_budget(semester)
            if fallback:
                shell.say(f"Using {fallback[0]}'s {format_currency(fallback[1])} until the treasurer sets {semester}. "
                          "Change it to plan against another figure; it isn't saved as a budget.", caption=True)
            else:
                shell.say(f"{escape(title)} has no budget set for {semester} yet, and none in earlier terms. Type the "
                          "amount you expect, just to plan against. It isn't saved as a budget.", caption=True)
            planning_budget = float(st.number_input(
                "Assumed budget", min_value=0.0, max_value=1_000_000.0, step=100.0, format="%.2f",
                value=float(fallback[1]) if fallback else 0.0,
                key=f"event_plan_assumed_{committee_id}_{semester}",
            ))
    with share_column:
        st.slider(
            "Share of budget for planned events", min_value=0, max_value=100, step=5, format="%d%%",
            value=int(round(saved_share * 100)), key=SHARE_KEY, on_change=_save_share, disabled=not can_edit,
            help="The rest is left as wiggle room for charges nobody planned.",
        )
    share = float(st.session_state.get(SHARE_KEY, round(saved_share * 100))) / 100

# --- Suggestions: laid out, edited in session, fitted to the budget ----------------

EDITS = f"event_plan_edits_{committee_id}_{semester}"
profiles = _profiles()
club_term = pd.DataFrame()
if not all_events.empty:
    days = pd.to_datetime(all_events["event_date"], errors="coerce").dt.date
    club_term = all_events[days.map(lambda d: d is not None and not pd.isna(d) and window[0] <= d <= window[1])].copy()
    club_term["day"] = days[club_term.index]

show_one_offs = bool(st.session_state.get(f"event_plan_one_offs_{committee_id}", False))
extra = {"include_one_offs": show_one_offs} if "include_one_offs" in inspect.signature(recommender.recommend).parameters else {}
recs: list = []
if profiles:
    recs = recommender.recommend(
        profiles, semester, window,
        planned=planned if not planned.empty else None,
        dismissed=frozenset(dismissed),
        club_events=club_term if not club_term.empty else None,
        **extra,
    )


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
    return dataclasses.replace(rec, **changes) if changes else rec


recs = [_edited(r) for r in recs]
fit = recommender.fit_to_budget(recs, planning_budget, share, planned_cost=planned_cost)
recs = sorted(fit.recommendations or recs, key=lambda r: (r.event_date, r.title))
by_key = {r.key: r for r in recs}

with shell.card("event-plan-fit", order=1):
    tone = "over" if fit.remaining < 0 else None
    shell.metric_row([
        {"label": "Budget", "value": _whole(fit.budget), "currency": False},
        {"label": f"Target ({share:.0%})", "value": _whole(fit.target), "currency": False},
        {"label": "Already planned", "value": _whole(fit.planned), "currency": False},
        {"label": "Suggestions that fit", "value": _whole(fit.suggested), "currency": False},
        {"label": "Wiggle room for extras", "value": _whole(fit.buffer), "currency": False},
        {"label": "Over the target" if fit.remaining < 0 else "Still to plan",
         "value": _whole(abs(fit.remaining)), "currency": False, "tone": tone},
    ])
    if fit.budget > 0:
        t = theme.tokens()
        scale = max(fit.budget, fit.planned + fit.suggested, 1.0)
        pct = lambda amount: max(0.0, min(100.0, amount / scale * 100))  # noqa: E731
        shell.html(
            '<div role="img" aria-label="Planned and suggested spending against the budget" '
            f'style="display:flex;height:12px;border-radius:6px;overflow:hidden;background:{t.SUBTLE}">'
            f'<div title="Planned" style="width:{pct(fit.planned):.1f}%;background:{t.ACCENT}"></div>'
            f'<div title="Suggestions that fit" style="width:{pct(fit.suggested):.1f}%;'
            f'background:{t.ACCENT_TINT};border:1px dashed {t.ACCENT}"></div></div>'
            f'<div style="position:relative;height:0"><div title="Target" style="position:absolute;'
            f'left:{pct(fit.target):.1f}%;top:-12px;height:12px;border-left:2px solid {t.INK}"></div></div>'
        )
    shell.say(
        f"Planned events and the suggestions you keep should stay under {format_currency(fit.target)}, "
        f"{share:.0%} of the budget. The other {format_currency(fit.buffer)} is for charges nobody planned.",
        caption=True,
    )

# --- The calendar and the suggestions ------------------------------------------------

color = committee_charts.committee_color(committee_id)


def _meta(cost: float, people) -> str:
    return f"${cost:,.0f}" + (f" · ~{int(people)} people" if people else "")


def _items() -> list[cal.CalendarItem]:
    items = []
    for row in planned_rows:
        day = pd.to_datetime(row.get("event_date"), errors="coerce")
        if pd.isna(day):
            continue
        pid = int(row["planned_event_id"])
        items.append(cal.CalendarItem(
            id=f"p:{pid}", date=day.date(), title=str(row["title"]), meta=_meta(float(row.get("estimated_cost") or 0),
                                                                              row.get("expected_attendance")),
            color=color, state=cal.PLANNED, tip=f"Planned: {row['title']}. Drag to move, click to edit."))
    for rec in recs:
        items.append(cal.CalendarItem(
            id=f"s:{rec.key}", date=rec.event_date, title=rec.title, meta=_meta(rec.estimated_cost, rec.expected_attendance)
            + ("" if rec.within_budget else " · over budget"),
            color=color, state=cal.SUGGESTED if rec.within_budget else cal.SUGGESTED_OVER,
            tip=f"Suggestion, not planned yet: {rec.reason}"))
    for event in club_term.itertuples():
        items.append(cal.CalendarItem(
            id=f"c:{event.event_id}", date=event.day, title=str(event.title),
            meta=str(event.start_time) if isinstance(event.start_time, str) else "",
            color=committee_charts.committee_color(int(event.committee_id) if pd.notna(event.committee_id) else None),
            state=cal.CLUB, tip=f"On the club calendar: {event.title}"))
    return items


def _wk(key: str) -> str:
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:10]


def _save_settings(new_dismissed: set[str]) -> bool:
    result = repo.save_event_plan_settings(
        int(committee_id), semester, {"budget_share": share, "dismissed_keys": sorted(new_dismissed)}, allowed, identity.email)
    if result.error:
        shell.notify("warning", result.error)
        return False
    return True


def _pick(rec) -> bool:
    result, _ = repo.save_planned_event(int(committee_id), semester, rec.as_planned_event(), allowed, identity.email)
    if result.error:
        shell.notify("warning", result.error)
        return False
    st.session_state.get(EDITS, {}).pop(rec.key, None)
    return True


def _set_edit(key: str, field: str, widget: str) -> None:
    st.session_state.setdefault(EDITS, {}).setdefault(key, {})[field] = st.session_state[widget]


def _move(event: cal.CalendarEvent) -> None:
    kind, _, ref = (event.id or "").partition(":")
    if event.date is None or not window[0] <= event.date <= window[1]:
        st.toast(f"That day isn't in {semester} ({window[0]:%b} {window[0].day} to {window[1]:%b} {window[1].day}).")
        return
    if kind == "s" and ref in by_key:
        st.session_state.setdefault(EDITS, {}).setdefault(ref, {})["date"] = event.date.isoformat()
        st.rerun()
    if kind == "p":
        row = next((r for r in planned_rows if str(r["planned_event_id"]) == ref), None)
        if row is None or str(row.get("event_date"))[:10] == event.date.isoformat():
            return
        result, _ = repo.save_planned_event(
            int(committee_id), semester, {"planned_event_id": int(ref), "event_date": event.date.isoformat()},
            allowed, identity.email)
        if result.error:
            shell.notify("warning", result.error)
            return
        st.toast(f"Moved {row['title']} to {event.date:%a %b} {event.date.day}.")
        st.rerun()


def _from_calendar(event: cal.CalendarEvent):
    """Act on what happened on the calendar; return a dialog to open, if any."""
    kind, _, ref = (event.id or "").partition(":")
    if event.type == "add":
        return ("new", event.date.isoformat()) if can_edit and event.date else None
    if event.type == "open":
        if kind == "p":
            return ("planned", ref)
        return ("suggested", ref) if kind == "s" and ref in by_key else None
    if not can_edit:
        return None
    if event.type == "move":
        _move(event)
    elif event.type == "pick" and kind == "s" and ref in by_key:
        if _pick(by_key[ref]):
            st.toast(f"Added {by_key[ref].title} to your plan.")
            st.rerun()
    return None


to_open = st.session_state.pop(OPEN_KEY, None)
calendar_column, suggestion_column = st.columns([3, 1.45], gap="medium")

with calendar_column:
    dated = [pd.to_datetime(r.get("event_date"), errors="coerce") for r in planned_rows]
    first_days = [d.date() for d in dated if pd.notna(d)] + [r.event_date for r in recs]
    start = min(first_days) if first_days else (TODAY if window[0] <= TODAY <= window[1] else window[0])
    shell.html('<span class="ais-plan-split" style="display:none"></span>' + cal.legend_markup())
    event = cal.plan_calendar(
        start, _items(), key=f"event_plan_cal_{committee_id}_{semester}", editable=can_edit,
        min_month=window[0], max_month=window[1], today=TODAY,
    )
    injected = st.session_state.pop(INJECT_KEY, None)
    if injected:
        event = cal.parse_trigger(injected)
    if event is not None:
        to_open = _from_calendar(event) or to_open
    shell.say(
        "Solid: your plan. Grey and dashed: suggestions, not planned yet (+ adds one). Plain grey: already on the "
        "club calendar. " + ("Drag an event to another day, or click it to edit. Click an empty day to add one."
                        if can_edit else "Only the committee's VP edits the plan."),
        caption=True,
    )

    # --- Your plan ---------------------------------------------------------------------
    head_left, head_right = st.columns([3, 1], vertical_alignment="center")
    head_left.markdown(f"#### Your plan · {len(planned_rows)} event{'s' if len(planned_rows) != 1 else ''}, "
                       f"{format_currency(planned_cost)}".replace("$", "\\$"))
    if can_edit and head_right.button("Add event", icon=":material/add:", key="event_plan_new"):
        to_open = ("new", None)
    if not planned_rows:
        shell.say(f"Nothing planned for {semester} yet. Pick from the suggestions, or add an event by hand.", caption=True)
    for row in sorted(planned_rows, key=lambda r: (_text(r.get("event_date")) or "9999", str(r["title"]))):
        day = pd.to_datetime(row.get("event_date"), errors="coerce")
        cells = st.columns([3, 1.4, 1.1, 1.1, 0.9], vertical_alignment="center")
        cells[0].markdown(f"**{escape(str(row['title']))}**" + (" · suggested" if row.get("source") == "suggested" else ""))
        cells[1].caption(f"{day:%a %b} {day.day}" if pd.notna(day) else "Not dated yet")
        cells[2].caption(f"~{int(row['expected_attendance'])} people" if row.get("expected_attendance") else "")
        cells[3].caption(format_currency(float(row.get("estimated_cost") or 0)).replace("$", "\\$"))
        if cells[4].button("Edit" if can_edit else "View", key=f"event_plan_edit_{row['planned_event_id']}"):
            to_open = ("planned", str(row["planned_event_id"]))

def _instance(rec, wk: str) -> None:
    """One dated suggestion: its own inputs and buttons (inside its kind's expander)."""
    st.caption(f"**{rec.event_date:%a %b} {rec.event_date.day}**"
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
    shell.say(f"**About {format_currency(rec.estimated_cost)}**", caption=True)
    add, skip = st.columns(2)
    if add.button("Add to plan", key=f"event_plan_pick_{wk}", disabled=not can_edit, width="stretch"):
        if _pick(rec):
            st.toast(f"Added {rec.title} to your plan.")
            st.rerun()
    if skip.button("Dismiss", key=f"event_plan_skip_{wk}", disabled=not can_edit, width="stretch"):
        if _save_settings(dismissed | {rec.key}):
            st.toast(f"Dismissed {rec.title}. Restore it any time.")
            st.rerun()


def _basis(group: list) -> tuple[str, bool]:
    """(sentence about where the cost came from, whether there is no spending data to go on)."""
    profile = next((r.profile for r in group if r.profile is not None), None)
    if profile is None:
        return "", False
    if profile.cost_basis == "no spending data" or not profile.costed_events:
        return "no spending data yet — set a cost", True
    n = profile.costed_events
    return f"from {n} costed event{'s' if n != 1 else ''}", False


def _kind_card(kind: str, group: list, tag: str) -> None:
    """One card per kind: dates as chips, the lot's cost, and the per-date editing inside an expander."""
    group = sorted(group, key=lambda r: r.event_date)
    basis, no_data = _basis(group)
    total = sum(r.estimated_cost for r in group)
    t = theme.tokens()
    chips = "".join(
        f'<span style="display:inline-block;margin:2px 4px 0 0;padding:1px 7px;border-radius:9px;'
        f'background:{t.SUBTLE};color:{t.INK_SOFT};font-size:.72rem">{r.event_date:%b} {r.event_date.day}</span>'
        for r in group)
    ok = all(r.within_budget for r in group)
    with st.container(border=True):
        shell.html(
            f'<div style="display:flex;justify-content:space-between;gap:8px"><b>{escape(kind)}'
            f'{f" · {len(group)} this semester" if len(group) > 1 else ""}</b>'
            f'{shell.pill("fits" if ok else "over budget", "on track" if ok else "over")}</div>'
            f'<div>{chips}</div>')
        shell.say(f"About {format_currency(total)}" + (" in all" if len(group) > 1 else "")
                  + (f" · {basis}" if basis else ""), caption=True)
        if can_edit and len(group) > 1:
            go, skip = st.columns(2)
            if go.button(f"Add all {len(group)}", key=f"event_plan_group_{tag}_{_wk(kind)}", width="stretch"):
                added = sum(1 for r in group if _pick(r))
                if added:
                    st.toast(f"Added {added} {kind} events to your plan.")
                    st.rerun()
            if skip.button("Dismiss all", key=f"event_plan_groupskip_{tag}_{_wk(kind)}", width="stretch"):
                if _save_settings(dismissed | {r.key for r in group}):
                    st.rerun()
        # Streamlit can't nest expanders, and the over-budget cards already sit in one.
        holder = (st.container() if tag == "over" else
                  st.expander("Dates, people and costs" if not no_data else "Set a cost", expanded=no_data and len(group) == 1))
        with holder:
            for rec in group:
                _instance(rec, _wk(rec.key))


def _by_kind(rows: list) -> list[tuple[str, list]]:
    groups: dict[str, list] = {}
    for rec in rows:
        groups.setdefault(rec.kind or rec.title, []).append(rec)
    return sorted(groups.items(), key=lambda kv: (-max(r.priority for r in kv[1]), kv[0]))


ADD_ALL = "event_plan_add_all_confirm"

with suggestion_column:
    st.markdown(f"#### Suggestions · {len(recs)}")
    if not profiles:
        shell.say(
            f"{escape(title)} has no past events with a date to learn from yet, so there's nothing to suggest. "
            "You can still add events by hand: click a day on the calendar, or use Add event.", caption=True)
    elif not recs:
        shell.say("Every suggestion for this semester is planned or dismissed.", caption=True)
    else:
        shell.say("From what this committee held before, most important first. Open a card to change people or costs; "
                  "the budget above follows.", caption=True)
    st.toggle("Show one-off ideas", key=f"event_plan_one_offs_{committee_id}",
              help="Things the committee did only once. Off by default.")
    fitting = [r for r in recs if r.within_budget]
    over = [r for r in recs if not r.within_budget]
    fit_total = sum(r.estimated_cost for r in fitting)
    all_left, restore_right = st.columns(2)
    if all_left.button(f"Add all that fit ({len(fitting)} · {format_currency(fit_total)})", key="event_plan_add_all",
                       type="primary", disabled=not can_edit or not fitting, width="stretch"):
        st.session_state[ADD_ALL] = True
    if restore_right.button(f"Restore dismissed ({len(dismissed)})", key="event_plan_restore",
                            disabled=not can_edit or not dismissed, width="stretch"):
        if _save_settings(set()):
            st.rerun()
    if st.session_state.get(ADD_ALL):
        if not fitting:
            st.session_state[ADD_ALL] = False
        else:
            shell.notify("warning", f"Add {len(fitting)} event{'s' if len(fitting) != 1 else ''}, "
                                    f"about {format_currency(fit_total)}, to your plan?")
            yes, no = st.columns(2)
            if yes.button("Yes, add them", key="event_plan_add_all_yes", type="primary", width="stretch"):
                added = sum(1 for r in fitting if _pick(r))
                st.session_state[ADD_ALL] = False
                if added:
                    st.toast(f"Added {added} event{'s' if added != 1 else ''} to your plan.")
                st.rerun()
            if no.button("Not now", key="event_plan_add_all_no", width="stretch"):
                st.session_state[ADD_ALL] = False
                st.rerun()

    with st.container(height=760, border=False):
        for kind, group in _by_kind(fitting):
            _kind_card(kind, group, "fit")
        if over:
            with st.expander(f"Over the budget ({len(over)})"):
                for kind, group in _by_kind(over):
                    _kind_card(kind, group, "over")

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
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


def _editor(mode: str, ref: str | None) -> None:
    """One form for every field of a planned event, a suggestion, or a new event."""
    rec = by_key.get(ref) if mode == "suggested" else None
    row = next((r for r in planned_rows if str(r["planned_event_id"]) == str(ref)), None) if mode == "planned" else None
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
        pre = date.fromisoformat(ref) if ref else None
        base = {"title": "", "day": pre or max(window[0], min(TODAY, window[1])), "start": "", "end": "", "place": "",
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
        shell.notify("warning", f"Delete {row['title']} from the {semester} plan? It was planned at "
                                f"{format_currency(float(row.get('estimated_cost') or 0))}. This can't be undone.")
        yes, keep, _ = st.columns([1.3, 1, 3])
        if yes.button("Yes, delete it", type="primary", key=prefix + "yes"):
            result = repo.delete_planned_event(int(row["planned_event_id"]), allowed, identity.email)
            if result.error:
                shell.notify("warning", result.error)
            else:
                st.toast(f"Deleted {row['title']}.")
                st.rerun()
        if keep.button("Keep it", key=prefix + "keep"):
            st.session_state[confirm_key] = False
            _refresh()
        return

    save_col, delete_col, _ = st.columns([1.4, 1.4, 3])
    label = {"planned": "Save changes", "suggested": "Add to plan", "new": "Add to plan"}[mode]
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
        result, _ = repo.save_planned_event(int(committee_id), semester, values, allowed, identity.email)
        if result.error:
            shell.notify("warning", result.error)
            return
        if rec is not None:
            st.session_state.get(EDITS, {}).pop(rec.key, None)
        st.toast(f"{'Saved' if row is not None else 'Added'} {cleaned[0]['title']}.")
        st.rerun()
    if row is not None and delete_col.button("Delete event", key=prefix + "delete"):
        st.session_state[confirm_key] = True
        _refresh()


if to_open is not None:
    mode, ref = to_open
    heading = {"planned": "Edit event" if can_edit else "Event", "suggested": "Suggested event", "new": "Add an event"}[mode]
    st.dialog(heading, width="large", on_dismiss="rerun")(_editor)(mode, ref)
