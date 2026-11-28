"""
Charges -- every charge drawn around the events it paid for (2026-11-27).

A month at a time, week by week: the charges on the left, the club's events on
the right, a line between each charge and its event. This is where a VP
confirms the links the rules inferred, or disputes one that is wrong, without
opening events one by one (domain/charge_links.py makes the picture,
ui/charge_map.py draws it).

Who may do what, the same rules as the Events page:

  VP          sees only their committee's charges (their budget lines) and every
              club event, but money only on their own committee's events.
              Confirms their own charges' inferred links; disputes a link with a
              short reason, which removes the link and puts the charge in the
              treasurer's Needs-attention queue as a flag (the VP never changes
              the booking); links their own unlinked or still-inferred charges
              to their own committee's events.
  Treasurer   sees everything, and also moves a charge to another event, unlinks
              it, and confirms any link.
  President   reads everything, changes nothing.
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from html import escape

import pandas as pd
import streamlit as st
from streamlit.errors import StreamlitAPIException

from ais_fmd import auth
from ais_fmd.config import categories, vp_committees
from ais_fmd.data import repositories as repo
from ais_fmd.domain import charge_links as cl
from ais_fmd.domain.money import format_currency
from ais_fmd.ui import charge_map, shell

auth.require(auth.Role.MEMBER)
identity = auth.current_user()
scoped = identity.committee_scoped
read_only = identity.read_only
is_treasurer = identity.can_write
can_act = is_treasurer or (scoped and not read_only)
TODAY = date.today()

PICK_KEY = "charges_pick"          # a trigger to act on this run (tests set it; the map sets it for real clicks)
SELECTED_KEY = "charges_selected"  # the charge whose panel is open
DISPUTE_KEY = "charges_dispute"    # the charge whose dispute dialog is open
CLOSED_KEY = "charges_panel_closed"
BULK_KEY = "charges_bulk"          # waiting for "yes, confirm all"

shell.environment_banner()
if scoped and identity.committee_id is None:
    shell.page_header("Charges", "Charges next to the events they paid for.")
    shell.empty_state("No committee assigned to your account", " Ask the treasurer to add your email under Officer Access.")
    st.stop()
my_title = vp_committees.title_for(identity.committee_id) if scoped else ""
shell.page_header(
    "Charges",
    f"{my_title}'s charges next to the events they paid for. Confirm the links that are right; dispute the ones that aren't."
    if scoped else
    "Every charge next to the event it paid for: confirm or dispute the links, week by week.",
)

bundle = repo.load_bundle()
all_events = repo.load_events()
links = repo.load_event_links()
committees = repo.load_committees()
committee_names = dict(zip(committees["CommitteeID"].astype(int), committees["Committee_Name"]))

if all_events.empty:
    shell.empty_state("No events yet", " Sync the event schedule on the Events page, then come back to match charges to events.")
    st.stop()

# A VP's own budget lines: the only charges they see, and the only events they
# see money for. Everyone else sees all of it (None).
my_ids: set[int] | None = set(vp_committees.budget_ids_for(identity.committee_id)) if scoped else None

money = bundle.transactions
if scoped:
    money = money[pd.to_numeric(money["budget_category"], errors="coerce").isin(my_ids)]

# --- Controls -----------------------------------------------------------------

months = cl.months_with_data(money, all_events)
if (TODAY.year, TODAY.month) not in months:
    months.append((TODAY.year, TODAY.month))
    months.sort()
MONTH_KEY = "charges_month"
if st.session_state.get(MONTH_KEY) not in months:
    st.session_state[MONTH_KEY] = cl.default_month(money, all_events, TODAY)


def _step(delta: int) -> None:
    index = months.index(st.session_state[MONTH_KEY]) + delta
    st.session_state[MONTH_KEY] = months[max(0, min(index, len(months) - 1))]


def _month_name(ym: tuple[int, int]) -> str:
    return f"{calendar.month_name[ym[1]]} {ym[0]}"


prev_column, month_column, next_column, scope_column, filter_column = st.columns([0.5, 2, 0.5, 2.2, 3], vertical_alignment="bottom")
at = months.index(st.session_state[MONTH_KEY])
prev_column.button("", icon=":material/chevron_left:", on_click=_step, args=(-1,), disabled=at == 0,
                   key="charges_prev", help="Previous month")
with month_column:
    year, month = st.selectbox("Month", months, format_func=_month_name, key=MONTH_KEY)
next_column.button("", icon=":material/chevron_right:", on_click=_step, args=(1,), disabled=at == len(months) - 1,
                   key="charges_next", help="Next month")

with scope_column:
    if scoped:
        st.text_input("Committee", value=my_title, disabled=True, key="charges_committee_fixed")
        scope_ids = my_ids
    else:
        present = sorted({categories.current_committee_id(c) for c in pd.to_numeric(money["budget_category"], errors="coerce").dropna()}
                         - {None}, key=lambda c: categories.committee_name(c))
        choice = st.selectbox("Committee", ["All committees", *[categories.committee_name(c) for c in present]],
                              key="charges_committee")
        if choice == "All committees":
            scope_ids = None
        else:
            wanted = next(c for c in present if categories.committee_name(c) == choice)
            # The committee's own line plus any retired line that folds into it.
            scope_ids = {wanted} | {line for line, (owner, _) in categories.RETIRED_LINES.items() if owner == wanted}

FILTERS = {"Needs review": cl.FILTER_REVIEW, "Confirmed": cl.FILTER_CONFIRMED, "All": cl.FILTER_ALL}
with filter_column:
    shown_label = st.segmented_control("Show", list(FILTERS), default="Needs review", key="charges_filter") or "Needs review"

start, end = cl.month_range(year, month)
full = cl.build(money, all_events, links, start, end, committees=committees, scope_ids=scope_ids, money_ids=my_ids)
model = cl.filtered(full, FILTERS[shown_label])

# --- Progress -----------------------------------------------------------------

done = cl.progress(full)
summary = f"**{done['confirmed']} of {done['total']}** charges confirmed in {calendar.month_name[month]}"
if done["need_you"]:
    summary += f" · **{done['need_you']}** need {'you' if scoped else 'a decision'}"
shell.say(summary)
shell.say(
    f"{done['inferred']} inferred, {done['suggested']} suggested, {done['unlinked']} not on an event. "
    "Solid line: confirmed. Dashed: inferred by the rules, nobody has checked. Dotted: only a suggestion."
    + (" Drag a charge onto an event to link it." if can_act else ""),
    caption=True,
)
if done["total"]:
    st.progress(done["confirmed"] / done["total"])

# --- Who may do what to a charge -----------------------------------------------

event_frame = all_events.copy()
event_frame["_day"] = pd.to_datetime(event_frame["event_date"], errors="coerce").dt.date
event_lookup = event_frame.set_index("event_id")


def _event_money_ok(event_id: int | None) -> bool:
    """May this identity book a charge to this event (money visible to them)?"""
    if event_id is None or event_id not in event_lookup.index:
        return False
    if not scoped:
        return True
    committee = pd.to_numeric(event_lookup.at[event_id, "committee_id"], errors="coerce")
    return pd.notna(committee) and int(committee) in my_ids


def _may_move(charge: cl.ChargeItem) -> bool:
    """Treasurer: any charge. VP: only a charge no one has confirmed (unlinked, suggested or inferred)."""
    return is_treasurer or (can_act and charge.state != cl.CONFIRMED)


def _event_name(event_id) -> str:
    if event_id not in event_lookup.index:
        return str(event_id)
    row = event_lookup.loc[event_id]
    return f"{pd.to_datetime(row['event_date']):%b} {pd.to_datetime(row['event_date']).day} · {row['title']}"


def _link_choices(charge: cl.ChargeItem) -> list[int]:
    near = event_frame[(event_frame["_day"] >= charge.day - timedelta(days=30)) & (event_frame["_day"] <= charge.day + timedelta(days=30))]
    ids = sorted((int(e) for e in near["event_id"] if _event_money_ok(int(e)) and int(e) != charge.event_id),
                 key=lambda e: (abs((event_lookup.at[e, "_day"] - charge.day).days), e))
    return ids


def _rerun_dialog() -> None:
    """Redraw just the open dialog (a full rerun outside one, e.g. in a test)."""
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


def _changed(message: str) -> None:
    st.toast(message)
    st.session_state[CLOSED_KEY] = st.session_state.get(SELECTED_KEY)   # the dialog stays shut after an action
    st.session_state.pop(DISPUTE_KEY, None)
    st.rerun()


def _link(charge: cl.ChargeItem, event_id: int) -> None:
    """Link `charge` to `event_id` as confirmed, if this identity may."""
    if not can_act or charge.id not in full.charges:
        shell.notify("warning", "You can't change this link.")
        return
    if not _may_move(charge):
        shell.notify("warning", "That link is confirmed, so only the treasurer can move it. Dispute it instead if it's wrong.")
        return
    if not _event_money_ok(event_id):
        shell.notify("warning", "You can only link charges to your own committee's events.")
        return
    result = repo.link_transactions_to_events([(charge.id, int(event_id))], identity.email)
    if result.error or result.failed:
        shell.notify("warning", result.error or "That charge couldn't be linked.")
        return
    _changed(f"Linked to {_event_name(int(event_id))}.")


def _confirm(ids: list[int]) -> None:
    result = repo.confirm_event_links(ids, None if is_treasurer else tuple(sorted(my_ids)), identity.email)
    if result.error:
        shell.notify("warning", result.error)
        return
    if result.failed:
        shell.notify("warning", f"{len(result.failed)} charge(s) weren't yours to confirm, so they were left alone.")
        return
    _changed(f"Confirmed {result.updated} link(s).")


# --- Dispute dialog -------------------------------------------------------------

def _dispute_step(charge: cl.ChargeItem) -> None:
    """Step two inside the charge dialog (dialogs can't nest): the reason, then send."""
    if charge.event_id is None:
        shell.say("This charge isn't linked to an event any more.", caption=True)
        return
    shell.say(f"Dispute the link to **{escape(_event_name(charge.event_id))}**. It is removed and this charge goes to "
              "the treasurer's review queue with your reason. Its category and amount aren't changed.", caption=True)
    note = st.text_area("Why isn't this charge for that event?", key=f"charges_dispute_note_{charge.id}", max_chars=500,
                        placeholder="For example: this was the Tuesday meeting snacks, not the mixer.")
    go, back, _ = st.columns([2.2, 1, 3])
    if go.button("Dispute and send to the treasurer", type="primary", key=f"charges_dispute_go_{charge.id}"):
        result = repo.dispute_event_link(charge.id, tuple(sorted(my_ids)), note, identity.email)
        if result.error:
            shell.notify("warning", result.error)
            return
        _changed("Disputed. The treasurer will see it with your reason.")
    if back.button("Back", key=f"charges_dispute_back_{charge.id}"):
        st.session_state.pop(DISPUTE_KEY, None)
        _rerun_dialog()


# --- The map ---------------------------------------------------------------------

draggable = {c.id for c in model.charges.values() if can_act and _may_move(c)}
droppable = {e.id for e in model.events.values() if can_act and _event_money_ok(e.id)}

# Test hook / non-JS path: a trigger left in session state is handled like a click.
selected: int | None = st.session_state.get(SELECTED_KEY)
queued = charge_map.parse_trigger(st.session_state.pop(PICK_KEY, None))


def _handle(trigger: tuple[str, int, int | None], *, rerun: bool) -> None:
    global selected
    kind, first, second = trigger
    if kind == "select":
        selected = first
        st.session_state[SELECTED_KEY] = first
        st.session_state.pop(CLOSED_KEY, None)
    elif kind == "event":
        if selected in full.charges and _event_money_ok(first) and can_act:
            st.session_state[f"charges_link_{selected}"] = first
            st.session_state.pop(CLOSED_KEY, None)   # reopen the charge's dialog with that event picked
    elif kind == "drop":
        charge = full.charges.get(first)
        if charge is None or second not in full.events:
            return
        if charge.event_id == second:
            return
        st.session_state[SELECTED_KEY] = first
        _link(charge, second)
        return
    if rerun:
        st.rerun()


if queued:
    _handle(queued, rerun=False)

if not full.charges and not full.events:
    shell.empty_state("Nothing in " + calendar.month_name[month], " No charges or events fall in this month.")
else:
    clicked = charge_map.render(model, key=f"charges_map_{year}_{month}", selected=selected,
                                draggable=draggable, droppable=droppable)
    if clicked:
        _handle(clicked, rerun=True)

# --- Bulk confirm -----------------------------------------------------------------

if can_act:
    bulk = cl.inferred_ids(model, my_ids)
    if st.button(f"Confirm all inferred in this view ({len(bulk)})", disabled=not bulk, key="charges_bulk_ask",
                 icon=":material/done_all:"):
        st.session_state[BULK_KEY] = True
    if st.session_state.get(BULK_KEY) and bulk:
        shell.notify("info", f"Confirm {len(bulk)} inferred link(s) in {calendar.month_name[month]}? "
                             "Only do this once you've looked at them: a confirmed link counts as what the event cost.")
        yes, no, _ = st.columns([1, 1, 4])
        if yes.button("Yes, confirm them", type="primary", key="charges_bulk_yes"):
            st.session_state.pop(BULK_KEY, None)
            _confirm(bulk)
        if no.button("Cancel", key="charges_bulk_no"):
            st.session_state.pop(BULK_KEY, None)
            st.rerun()
    elif not bulk:
        st.session_state.pop(BULK_KEY, None)

# --- The selected charge: a dialog over the map ------------------------------------

def _panel_closed() -> None:
    st.session_state[CLOSED_KEY] = st.session_state.get(SELECTED_KEY)
    st.session_state.pop(DISPUTE_KEY, None)


def _panel(charge_id: int) -> None:
    charge = full.charges.get(charge_id)
    if charge is None:
        shell.say("This charge isn't in the month you're looking at.", caption=True)
        return
    event = full.events.get(charge.event_id) if charge.event_id is not None else None
    word = {cl.CONFIRMED: "Confirmed", cl.INFERRED: "Inferred by the rules, not yet confirmed",
            cl.SUGGESTED: "Suggested only, not linked", cl.UNLINKED: "Not linked to an event"}[charge.state]
    shell.html(shell.pill(word, "muted"))
    facts = [f"{charge.day:%b} {charge.day.day}", charge.category]
    if event is not None:
        facts.append(f"{'on' if charge.state != cl.SUGGESTED else 'may belong to'} {event.title} ({event.day:%b} {event.day.day})")
    shell.say(escape(" · ".join(facts)), caption=True)
    shell.say(escape(charge.details), caption=True)
    if charge.reason:
        extra = f" ({round(charge.confidence * 100)}% sure)" if charge.confidence is not None else (
            f" ({charge.confidence_label} confidence)" if charge.confidence_label else "")
        shell.say(f"{'Likely match (weaker evidence): ' if charge.likely else 'Why: '}{escape(charge.reason)}{extra}", caption=True)

    if st.session_state.get(DISPUTE_KEY) == charge.id and scoped and can_act:
        _dispute_step(charge)
        return
    if not can_act:
        shell.say("Read-only: the treasurer and the committee's VP confirm links.", caption=True)
    else:
        buttons = st.columns([1.3, 1.3, 1.3, 4])
        if charge.state == cl.INFERRED and buttons[0].button("Confirm link", type="primary", key=f"charges_confirm_{charge.id}",
                                                                icon=":material/check:"):
            _confirm([charge.id])
        if charge.state in (cl.INFERRED, cl.CONFIRMED) and scoped and buttons[1].button(
                "Dispute…", key=f"charges_dispute_open_{charge.id}", icon=":material/flag:"):
            st.session_state[DISPUTE_KEY] = charge.id
            _rerun_dialog()
        if charge.state in (cl.INFERRED, cl.CONFIRMED) and is_treasurer and buttons[1].button(
                "Unlink", key=f"charges_unlink_{charge.id}", icon=":material/link_off:"):
            result = repo.unlink_transaction_from_event(charge.id, identity.email)
            if result.error:
                shell.notify("warning", result.error)
            else:
                _changed("Unlinked.")
        if charge.state == cl.SUGGESTED and event is not None and _event_money_ok(event.id) and buttons[0].button(
                "Link to suggested event", type="primary", key=f"charges_accept_{charge.id}", icon=":material/link:"):
            _link(charge, event.id)

        if _may_move(charge):
            choices = _link_choices(charge)
            link_key = f"charges_link_{charge.id}"
            if link_key not in st.session_state and charge.state == cl.SUGGESTED and event is not None and event.id in choices:
                st.session_state[link_key] = event.id
            if st.session_state.get(link_key) not in choices:
                st.session_state.pop(link_key, None)
            label = "Link to event" if charge.state in (cl.UNLINKED, cl.SUGGESTED) else "Move to another event"
            pick_column, go_column = st.columns([4, 1.4], vertical_alignment="bottom")
            target = pick_column.selectbox(
                label, choices, index=None, format_func=_event_name, key=link_key,
                placeholder="Events within a month of this charge" + (" (your committee's)" if scoped else ""),
            )
            if go_column.button(label, disabled=target is None, key=f"charges_link_go_{charge.id}"):
                _link(charge, int(target))
        elif scoped:
            shell.say("Confirmed links can only be moved by the treasurer. If this one is wrong, dispute it.", caption=True)


_shown = full.charges.get(selected) if selected is not None else None
if _shown is None:
    shell.say("Click a charge to see why it was linked and to confirm, dispute or link it."
              + ("" if can_act else " You have read-only access, so there is nothing to change."), caption=True)
elif st.session_state.get(CLOSED_KEY) != selected:
    st.dialog(f"{_shown.label} · {format_currency(_shown.amount)}", width="large", on_dismiss=_panel_closed)(_panel)(selected)
else:
    shell.say(f"Selected: {_shown.label} · {format_currency(_shown.amount)}. Click it again to reopen.", caption=True)
