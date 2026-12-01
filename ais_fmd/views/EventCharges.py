"""
Charges -- every charge drawn around the events it paid for (2026-11-27).

A month at a time, week by week: the charges on the left, the club's events on
the right, a line between each charge and its event. This is where a VP
confirms the links the rules guessed, or says "not this event", without
opening events one by one (domain/charge_links.py makes the picture,
ui/charge_map.py draws it).

How sure a link is uses one set of words everywhere: Confirmed, Strong match,
Probable, Weak guess, Suggestion, Not on an event. Each Strong match / Probable /
Weak guess box has its own "Confirm" button; a bulk confirm covers Strong and
Probable only and states the dollars it touches; weak guesses are always checked
one by one.

Who may do what, the same rules as the Events page:

  VP          sees only their committee's charges (their budget lines) and every
              club event, but money only on their own committee's events.
              Confirms their own charges' guessed links; says "Not this event"
              with a short reason, which removes the link and puts the charge in
              the treasurer's Needs-attention queue as a flag (the VP never
              changes the booking); links their own unlinked or still-guessed
              charges to their own committee's events.
  Treasurer   sees everything, and also moves a charge to another event, unlinks
              it (with an optional reason), and confirms any link.
  President   reads everything, changes nothing ("View only").

The page body is one fragment, so a confirm or a link redraws the map, the
dollar strip and the buttons without rerunning the whole app. The dialog is
defined once, at module level.
"""

from __future__ import annotations

import calendar
import inspect
from datetime import date, datetime, timedelta
from html import escape
from types import SimpleNamespace

import pandas as pd
import streamlit as st
from streamlit.errors import StreamlitAPIException

from ais_fmd import auth
from ais_fmd.config import categories, vp_committees
from ais_fmd.data import repositories as repo
from ais_fmd.domain import charge_links as cl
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
DISPUTE_KEY = "charges_dispute"    # the charge whose "Not this event" step is open
UNLINK_KEY = "charges_unlink_step"  # the charge whose unlink-reason step is open
CLOSED_KEY = "charges_panel_closed"
BULK_KEY = "charges_bulk"          # waiting for "yes, confirm them"
UNDO_KEY = "charges_undo"          # the one reversible last change: {"tid", "event_id" (to go back to, or None to unlink), "text"}
FULL_RERUN_KEY = "_charges_full_rerun"
TOAST_KEY = "_charges_toast"
ANNOUNCE_KEY = "_charges_announce"  # said once to screen readers
FOCUS_KEY = "_charges_refocus"      # the charge to give focus back to after its dialog closed
TABLE_KEY = "charges_table"
MONTH_KEY = "charges_month"

CTX = SimpleNamespace()   # this run's data, for the dialog (a module-level function) to read

shell.environment_banner()
if scoped and identity.committee_id is None:
    shell.page_header("Charges", "Charges next to the events they paid for.")
    shell.empty_state("No committee assigned to your account", " Ask the treasurer to add your email under Officer Access.")
    st.stop()
my_title = vp_committees.title_for(identity.committee_id) if scoped else ""
shell.page_header(
    "Charges",
    f"{my_title}'s charges next to the events they paid for. Confirm the links that are right; say \"Not this event\" on the ones that aren't."
    if scoped else
    "Every charge next to the event it paid for: confirm or question the links, week by week.",
)
if not can_act:
    shell.html(shell.pill("View only", "muted"))

# A VP's own budget lines: the only charges they see, and the only events they
# see money for. Everyone else sees all of it (None).
my_ids: set[int] | None = set(vp_committees.budget_ids_for(identity.committee_id)) if scoped else None


# --- Small helpers -------------------------------------------------------------------

def _month_name(ym: tuple[int, int]) -> str:
    return f"{calendar.month_name[ym[1]]} {ym[0]}"


def _dow(day: date) -> str:
    return f"{day:%a} {day:%b} {day.day}"


def _event_money_ok(event_id: int | None) -> bool:
    """May this identity book a charge to this event (money visible to them)?"""
    lookup = CTX.event_lookup
    if event_id is None or event_id not in lookup.index:
        return False
    if not scoped:
        return True
    committee = pd.to_numeric(lookup.at[event_id, "committee_id"], errors="coerce")
    return pd.notna(committee) and int(committee) in my_ids


def _may_move(charge: cl.ChargeItem) -> bool:
    """Treasurer: any charge. VP: only a charge no one has confirmed (unlinked, suggested or guessed)."""
    return is_treasurer or (can_act and charge.state != cl.CONFIRMED)


def _event_name(event_id) -> str:
    lookup = CTX.event_lookup
    if event_id not in lookup.index:
        return str(event_id)
    row = lookup.loc[event_id]
    return f"{_dow(pd.to_datetime(row['event_date']).date())} · {row['title']}"


def _event_title(event_id) -> str:
    lookup = CTX.event_lookup
    return str(lookup.at[event_id, "title"]) if event_id in lookup.index else "that event"


def _link_choices(charge: cl.ChargeItem) -> list[int]:
    frame = CTX.event_frame
    lookup = CTX.event_lookup
    near = frame[(frame["_day"] >= charge.day - timedelta(days=30)) & (frame["_day"] <= charge.day + timedelta(days=30))]
    return sorted((int(e) for e in near["event_id"] if _event_money_ok(int(e)) and int(e) != charge.event_id),
                  key=lambda e: (abs((lookup.at[e, "_day"] - charge.day).days), e))


def _in_fragment_run() -> bool:
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        ctx = get_script_run_ctx()
        return bool(ctx and getattr(ctx, "fragment_ids_this_run", None))
    except Exception:  # noqa: BLE001
        return False


def _rerun_part() -> None:
    """Redraw just this fragment (the map area, or the open dialog) when one is rerunning; otherwise a full rerun."""
    if not _in_fragment_run():
        # A full run: finish the fragment, then rerun once it has returned (see the bottom of the page).
        st.session_state[FULL_RERUN_KEY] = True
        return
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


def _done(message: str, *, from_dialog: bool = False, refocus: int | None = None) -> None:
    """Close the loop: a toast, a spoken line, focus back on the charge. A dialog needs a full rerun to close."""
    from streamlit import runtime
    if from_dialog or (runtime.exists() and _in_fragment_run()):
        st.toast(message)
    else:
        st.session_state[TOAST_KEY] = message   # shown after the fragment returns (a toast inside one, in a full run, confuses the test runner)
    st.session_state[ANNOUNCE_KEY] = message
    if refocus is not None:
        st.session_state[FOCUS_KEY] = refocus
    if from_dialog:
        st.session_state[CLOSED_KEY] = st.session_state.get(SELECTED_KEY)
        st.session_state.pop(DISPUTE_KEY, None)
        st.session_state.pop(UNLINK_KEY, None)
        st.rerun()
    _rerun_part()


def _supports_reason(func) -> bool:
    try:
        return "reason" in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def _link(charge: cl.ChargeItem, event_id: int, *, from_dialog: bool = False) -> None:
    """Link `charge` to `event_id` as confirmed, if this identity may."""
    full = CTX.full
    if not can_act or charge.id not in full.charges:
        shell.notify("warning", "You can't change this link.")
        return
    if not _may_move(charge):
        shell.notify("warning", "That link is confirmed, so only the treasurer can move it. Say \"Not this event\" if it's wrong.")
        return
    if not _event_money_ok(event_id):
        shell.notify("warning", "You can only link charges to your own committee's events.")
        return
    result = repo.link_transactions_to_events([(charge.id, int(event_id))], identity.email)
    if result.error or result.failed:
        shell.notify("warning", result.error or "That charge couldn't be linked.")
        return
    # One undo slot, only for what existing calls can reverse exactly.
    if charge.tier in (cl.T_NONE, cl.T_SUGGESTION):
        st.session_state[UNDO_KEY] = {"tid": charge.id, "event_id": None, "text": f"linking {charge.label} to {_event_title(event_id)}"}
    elif charge.tier == cl.T_CONFIRMED and charge.event_id is not None:
        st.session_state[UNDO_KEY] = {"tid": charge.id, "event_id": charge.event_id, "text": f"moving {charge.label} to {_event_title(event_id)}"}
    else:
        st.session_state.pop(UNDO_KEY, None)
    if from_dialog:
        st.session_state[SELECTED_KEY] = charge.id
    _done(f"Linked {charge.label} to {_event_name(int(event_id))}.", from_dialog=from_dialog, refocus=charge.id)


def _confirm(ids: list[int], *, from_dialog: bool = False) -> None:
    full = CTX.full
    amount = sum(full.charges[i].amount for i in ids if i in full.charges)
    first = full.charges.get(ids[0]) if len(ids) == 1 else None
    count = cl.confirmed_cost_count(full, first.event_id) if first is not None else None
    result = repo.confirm_event_links(ids, None if is_treasurer else tuple(sorted(my_ids)), identity.email)
    if result.error:
        shell.notify("warning", result.error)
        return
    if result.failed:
        shell.notify("warning", f"{cl.plural(len(result.failed), 'charge')} weren't yours to confirm, so they were left alone."
                     if len(result.failed) != 1 else "That charge wasn't yours to confirm, so it was left alone.")
        return
    if first is not None:
        title = _event_title(first.event_id)
        message = ("Confirmed." if count is None else f"Confirmed. {title} now has {cl.plural(count, 'confirmed cost')}.")
    else:
        message = f"Confirmed {cl.plural(result.updated, 'link')} · ${amount:,.0f}."
    st.session_state.pop(UNDO_KEY, None)   # confirming can't be undone here; an older undo would now be misleading
    _done(message, from_dialog=from_dialog, refocus=first.id if first is not None else None)


def _history_lines(charge_id: int) -> list[str]:
    """What happened to this charge's link, from the repository's history when it has one."""
    loader = getattr(repo, "load_link_history", None)
    if loader is None:
        return []
    try:
        frame = loader(charge_id)
    except Exception:  # noqa: BLE001 - history is a nicety, never a reason to break the dialog
        return []
    if frame is None or getattr(frame, "empty", True):
        return []

    def pick(row: dict, names: tuple[str, ...]):
        for name in names:
            value = row.get(name)
            if value is not None and not pd.isna(value) and str(value).strip():
                return value
        return None

    lines = []
    # load_link_history is newest first; its text is old_value -> new_value
    # ("inferred" -> "confirmed: GBM (2026-11-05)", "unlinked: <reason>", "disputed").
    for row in frame.to_dict("records")[:5]:
        after, before = pick(row, ("new_value",)), pick(row, ("old_value",))
        if after:
            action = str(after)
        elif before:
            action = f"unlinked from {before}"
        else:
            action = str(pick(row, ("action", "event", "change", "kind")) or "Changed").replace("_", " ")
        who = pick(row, ("actor", "by", "changed_by", "user", "linked_by"))
        when = pd.to_datetime(pick(row, ("at", "changed_at", "created_at", "timestamp", "rejected_at")), errors="coerce")
        why = pick(row, ("reason", "note"))
        text = action[:1].upper() + action[1:]
        if who:
            text += f" by {who}"
        if not pd.isna(when):
            text += f" on {_dow(when.date())}"
        if why:
            text += f": {why}"
        lines.append(text)
    return lines


# --- The charge dialog ------------------------------------------------------------------

def _panel_closed() -> None:
    st.session_state[CLOSED_KEY] = st.session_state.get(SELECTED_KEY)
    st.session_state[FOCUS_KEY] = st.session_state.get(SELECTED_KEY)
    st.session_state.pop(DISPUTE_KEY, None)
    st.session_state.pop(UNLINK_KEY, None)


def _dispute_step(charge: cl.ChargeItem) -> None:
    """Step two inside the dialog (dialogs can't nest): the reason, then send."""
    if charge.event_id is None:
        shell.say("This charge isn't linked to an event any more.", caption=True)
        return
    shell.say(f"**Not this event: {escape(_event_name(charge.event_id))}.** The link is removed and this charge goes to "
              "the treasurer's review queue with your reason. Its category and amount aren't changed.", caption=True)
    note = st.text_area("Why isn't this charge for that event?", key=f"charges_dispute_note_{charge.id}", max_chars=500,
                        placeholder="For example: this was the Tuesday meeting snacks, not the mixer.")
    go, back, _ = st.columns([2.2, 1, 3])
    if go.button("Send to the treasurer", type="primary", key=f"charges_dispute_go_{charge.id}"):
        result = repo.dispute_event_link(charge.id, tuple(sorted(my_ids)), note, identity.email)
        if result.error:
            shell.notify("warning", result.error)
            return
        _done("Sent to the treasurer with your reason.", from_dialog=True, refocus=charge.id)
    if back.button("Back", key=f"charges_dispute_back_{charge.id}"):
        st.session_state.pop(DISPUTE_KEY, None)
        _rerun_part()


def _unlink_step(charge: cl.ChargeItem) -> None:
    """Treasurer's unlink, second step: an optional reason, then do it."""
    shell.say(f"Unlink **{escape(charge.label)}** from **{escape(_event_title(charge.event_id))}**? "
              "Its category and amount aren't changed.", caption=True)
    reason = st.text_input("Reason (optional)", key=f"charges_unlink_reason_{charge.id}", max_chars=300)
    go, back, _ = st.columns([1.2, 1, 4])
    if go.button("Unlink", type="primary", key=f"charges_unlink_go_{charge.id}", icon=":material/link_off:"):
        func = repo.unlink_transaction_from_event
        result = func(charge.id, identity.email, reason=reason.strip()) if reason.strip() and _supports_reason(func) \
            else func(charge.id, identity.email)
        if result.error:
            shell.notify("warning", result.error)
        else:
            st.session_state.pop(UNDO_KEY, None)
            _done("Unlinked.", from_dialog=True, refocus=charge.id)
    if back.button("Back", key=f"charges_unlink_back_{charge.id}"):
        st.session_state.pop(UNLINK_KEY, None)
        _rerun_part()


def _alternatives(charge: cl.ChargeItem) -> list[tuple[int, float]]:
    """Up to two other events nearby, best first, never a pair that was disputed, only ones this viewer may book to."""
    if not can_act or not _may_move(charge):
        return []
    allowed = {int(e) for e in CTX.event_frame["event_id"] if _event_money_ok(int(e))}
    return cl.runner_ups(CTX.money, charge.id, CTX.all_events, CTX.committees, exclude_event=charge.event_id,
                         rejected=CTX.rejections, allowed_event_ids=allowed)


def _panel(charge_id: int) -> None:
    full = CTX.full
    charge = full.charges.get(charge_id)
    if charge is None:
        shell.say("This charge isn't in the month you're looking at.", caption=True)
        return
    event = full.events.get(charge.event_id) if charge.event_id is not None else None
    shell.say(f"### {escape(charge.label)} · {charge_map._money(charge.amount)}")
    score = charge.match_score
    tip = f' title="match score {score:.2f}"' if score is not None and charge.tier != cl.T_CONFIRMED else ""
    shell.html(f'<span class="ais-pill ais-muted"{tip}>{escape(charge_map.state_text(charge))}</span>')
    facts = [_dow(charge.day), charge.category]
    if event is not None:
        facts.append(f"{'on' if charge.state != cl.SUGGESTED else 'may belong to'} {event.title} ({_dow(event.day)})")
    shell.say(escape(" · ".join(facts)), caption=True)
    if charge.rejected_event_id is not None:
        shell.say(f"**Not this event: {escape(_event_title(charge.rejected_event_id))}** — sent to the treasurer "
                  f"{cl.age_text(charge.rejected_at, TODAY) or 'already'}.", caption=True)
    if charge.reason:
        committee = categories.committee_name(charge.committee_id) if charge.committee_id is not None else None
        shell.say(f"**Why:** {escape(cl.plain_why(charge.reason, event.title if event else None, committee=None if scoped else committee, likely=charge.likely))}",
                  caption=True)
    with st.expander("Show bank text"):
        st.code(charge.details or "(no bank text)", language=None)
    history = _history_lines(charge.id)
    if history:
        shell.say("**History:** " + " · ".join(escape(h) for h in history), caption=True)

    if st.session_state.get(DISPUTE_KEY) == charge.id and scoped and can_act:
        _dispute_step(charge)
        return
    if st.session_state.get(UNLINK_KEY) == charge.id and is_treasurer:
        _unlink_step(charge)
        return
    if not can_act:
        shell.say("View only: the treasurer and the committee's VP confirm links.", caption=True)
        return

    buttons = st.columns([1.4, 1.5, 1.5, 3])
    if charge.tier in cl.UNCONFIRMED_TIERS and buttons[0].button(
            "Confirm", type="primary", key=f"charges_confirm_{charge.id}", icon=":material/check:"):
        _confirm([charge.id], from_dialog=True)
    if charge.state == cl.SUGGESTED and event is not None and _event_money_ok(event.id) and buttons[0].button(
            "Link to suggested event", type="primary", key=f"charges_accept_{charge.id}", icon=":material/link:"):
        _link(charge, event.id, from_dialog=True)
    if charge.state in (cl.INFERRED, cl.CONFIRMED) and scoped and buttons[1].button(
            "Not this event", key=f"charges_dispute_open_{charge.id}", icon=":material/flag:"):
        st.session_state[DISPUTE_KEY] = charge.id
        _rerun_part()
    if charge.state in (cl.INFERRED, cl.CONFIRMED) and is_treasurer and buttons[1].button(
            "Unlink", key=f"charges_unlink_{charge.id}", icon=":material/link_off:"):
        st.session_state[UNLINK_KEY] = charge.id
        _rerun_part()

    others = _alternatives(charge)
    if others:
        shell.say("**Other events nearby**", caption=True)
        for event_id, score_ in others:
            name_col, go_col = st.columns([4, 1.6], vertical_alignment="center")
            name_col.markdown(f"{escape(_event_name(event_id))}", help=f"match score {score_:.2f}")
            if go_col.button("Link here instead", key=f"charges_alt_{charge.id}_{event_id}"):
                _link(charge, int(event_id), from_dialog=True)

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
            _link(charge, int(target), from_dialog=True)
    elif scoped:
        shell.say("Confirmed links can only be moved by the treasurer. If this one is wrong, choose \"Not this event\".", caption=True)


# Defined once, at module level (a dialog created inside a rerun can desync, streamlit#17011); the charge is named in its first line.
_charge_dialog = st.dialog("Charge", width="large", on_dismiss=_panel_closed)(_panel)


# --- The committee table ---------------------------------------------------------------

def _table_pick() -> None:
    """A click on a committee row sets the committee filter (runs before the rerun, so the selectbox may be written)."""
    state = st.session_state.get(TABLE_KEY)
    rows = list(getattr(getattr(state, "selection", None), "rows", None) or [])
    names = st.session_state.get("_charges_table_names") or []
    if rows and rows[0] < len(names) and names[rows[0]] in (st.session_state.get("_charges_committee_options") or []):
        st.session_state["charges_committee"] = names[rows[0]]


# --- The page --------------------------------------------------------------------------

@st.fragment
def _charges_area() -> None:
    bundle = repo.load_bundle()
    all_events = repo.load_events()
    links = repo.load_event_links()
    committees = repo.load_committees()
    loader = getattr(repo, "load_link_rejections", None)
    try:
        rejections = loader() if loader is not None else None
    except Exception:  # noqa: BLE001 - rejections are an extra guard, not a requirement
        rejections = None

    if all_events.empty:
        shell.empty_state("No events yet", " Sync the event schedule on the Events page, then come back to match charges to events.")
        return

    money = bundle.transactions
    if scoped:
        money = money[pd.to_numeric(money["budget_category"], errors="coerce").isin(my_ids)]

    # --- Controls
    months = cl.months_with_data(money, all_events)
    if (TODAY.year, TODAY.month) not in months:
        months.append((TODAY.year, TODAY.month))
        months.sort()
    if st.session_state.get(MONTH_KEY) not in months:
        st.session_state[MONTH_KEY] = cl.default_month(money, all_events, TODAY)

    def _step(delta: int) -> None:
        index = months.index(st.session_state[MONTH_KEY]) + delta
        st.session_state[MONTH_KEY] = months[max(0, min(index, len(months) - 1))]

    prev_column, month_column, next_column, scope_column, filter_column = st.columns([0.5, 2, 0.5, 2.2, 3], vertical_alignment="bottom")
    at = months.index(st.session_state[MONTH_KEY])
    prev_column.button("", icon=":material/chevron_left:", on_click=_step, args=(-1,), disabled=at == 0,
                       key="charges_prev", help="Previous month")
    with month_column:
        year, month = st.selectbox("Month", months, format_func=_month_name, key=MONTH_KEY)
    next_column.button("", icon=":material/chevron_right:", on_click=_step, args=(1,), disabled=at == len(months) - 1,
                       key="charges_next", help="Next month")

    all_committees = False
    with scope_column:
        if scoped:
            st.text_input("Committee", value=my_title, disabled=True, key="charges_committee_fixed")
            scope_ids = my_ids
            scope_label = my_title
        else:
            present = sorted({categories.current_committee_id(c) for c in pd.to_numeric(money["budget_category"], errors="coerce").dropna()}
                             - {None}, key=lambda c: categories.committee_name(c))
            options = ["All committees", *[categories.committee_name(c) for c in present]]
            st.session_state["_charges_committee_options"] = options
            choice = st.selectbox("Committee", options, key="charges_committee")
            if choice == "All committees":
                scope_ids, scope_label, all_committees = None, "All committees", True
            else:
                wanted = next(c for c in present if categories.committee_name(c) == choice)
                scope_label = choice
                # The committee's own line plus any retired line that folds into it.
                scope_ids = {wanted} | {line for line, (owner, _) in categories.RETIRED_LINES.items() if owner == wanted}

    FILTERS = {"Needs review": cl.FILTER_REVIEW, "Confirmed": cl.FILTER_CONFIRMED, "All": cl.FILTER_ALL}
    with filter_column:
        shown_label = st.segmented_control("Show", list(FILTERS), default="Needs review", key="charges_filter") or "Needs review"

    start, end = cl.month_range(year, month)
    full = cl.build(money, all_events, links, start, end, committees=committees, scope_ids=scope_ids, money_ids=my_ids,
                    rejections=rejections)
    model = cl.filtered(full, FILTERS[shown_label])
    month_word = calendar.month_name[month]

    event_frame = all_events.copy()
    event_frame["_day"] = pd.to_datetime(event_frame["event_date"], errors="coerce").dt.date
    CTX.all_events, CTX.event_frame, CTX.event_lookup = all_events, event_frame, event_frame.set_index("event_id")
    CTX.full, CTX.model, CTX.money, CTX.committees, CTX.rejections = full, model, money, committees, rejections

    # --- The month in dollars
    done = cl.progress(full)
    summary = f"**{done['confirmed']} of {cl.plural(done['total'], 'charge')}** confirmed in {month_word}"
    reviewable = done["need_you"] + done["unlinked"]
    if reviewable:
        summary += f" · **{reviewable}** need {'you' if scoped else 'a decision'}"
    shell.say(summary)
    if full.charges:
        st.html(charge_map.money_strip(cl.money_picture(full), month_word))
        tiers = {t: sum(1 for c in full.charges.values() if c.tier == t) for t in cl.TIERS}
        shell.say(" · ".join(f"{cl.TIER_WORDS[t]} {tiers[t]}" for t in cl.TIERS if tiers[t])
                  + (" · Drag a charge onto an event to link it." if can_act else ""), caption=True)

    if all_committees and full.charges:
        rows = cl.committee_table(full, TODAY)
        table = pd.DataFrame({
            "Committee": [r["name"] for r in rows],
            "Confirmed": [r["confirmed"] for r in rows],
            "Not yet confirmed": [r["unconfirmed"] for r in rows],
            "To review": [r["review"] for r in rows],
            "Oldest unconfirmed": ["" if r["oldest"] is None else cl.plural(r["oldest"], "day") for r in rows],
        })
        st.session_state["_charges_table_names"] = list(table["Committee"])
        st.dataframe(
            table, hide_index=True, width="stretch", key=TABLE_KEY, on_select=_table_pick, selection_mode="single-row",
            column_config={"Confirmed": st.column_config.NumberColumn(format="$%d"),
                           "Not yet confirmed": st.column_config.NumberColumn(format="$%d"),
                           "To review": st.column_config.NumberColumn(help="Charges that aren't confirmed yet, including suggestions and charges on no event")},
        )
        st.caption("Click a committee to look at just its charges.")

    # --- Who may do what
    draggable = {c.id for c in model.charges.values() if can_act and _may_move(c)}
    droppable = {e.id for e in model.events.values() if can_act and _event_money_ok(e.id)}
    confirmable = {c.id for c in model.charges.values()
                   if can_act and c.tier in cl.UNCONFIRMED_TIERS and (my_ids is None or (c.committee_id is not None and c.committee_id in my_ids))}
    notes = {c.id: f"Not this event: {_event_title(c.rejected_event_id)} — sent to the treasurer "
                   f"{cl.age_text(c.rejected_at, TODAY) or 'already'}"
             for c in model.charges.values() if c.rejected_event_id is not None}

    # Test hook / non-JS path: a trigger left in session state is handled like a click.
    selected: int | None = st.session_state.get(SELECTED_KEY)
    queued = charge_map.parse_trigger(st.session_state.pop(PICK_KEY, None))

    def _handle(trigger: tuple[str, int, int | None], *, rerun: bool) -> None:
        nonlocal selected
        kind, first, second = trigger
        if kind == "select":
            selected = first
            st.session_state[SELECTED_KEY] = first
            st.session_state.pop(CLOSED_KEY, None)
        elif kind == "confirm":
            charge = full.charges.get(first)
            if charge is not None and can_act and charge.tier in cl.UNCONFIRMED_TIERS:
                _confirm([first])
            return
        elif kind == "confirmweek":
            try:
                monday = datetime.strptime(str(first), "%Y%m%d").date()
            except ValueError:
                return
            week = next((w for w in full.weeks if w.start == monday), None)
            ids = cl.week_strong_ids(full, week, my_ids) if week is not None and can_act else []
            if ids:
                _confirm(ids)
            return
        elif kind == "event":
            if selected in full.charges and _event_money_ok(first) and can_act:
                st.session_state[f"charges_link_{selected}"] = first
                st.session_state.pop(CLOSED_KEY, None)   # reopen the charge's dialog with that event picked
        elif kind == "drop":
            charge = full.charges.get(first)
            if charge is None or second not in full.events or charge.event_id == second:
                return
            _link(charge, second)
            return
        if rerun:
            _rerun_part()

    if queued:
        _handle(queued, rerun=False)

    # --- Undo (one slot)
    undo = st.session_state.get(UNDO_KEY)
    if can_act and undo and undo.get("tid") in full.charges:
        text_col, undo_col = st.columns([5, 1.6], vertical_alignment="center")
        text_col.caption(f"Last change: {undo['text']}.")
        if undo_col.button("Undo last change", key="charges_undo_go", icon=":material/undo:"):
            if undo["event_id"] is None:
                result = repo.unlink_transaction_from_event(undo["tid"], identity.email)
            else:
                result = repo.link_transactions_to_events([(undo["tid"], undo["event_id"])], identity.email)
            st.session_state.pop(UNDO_KEY, None)
            if result.error or getattr(result, "failed", None):
                shell.notify("warning", result.error or "That couldn't be undone.")
            else:
                _done("Undone.", refocus=undo["tid"])

    # --- The map
    dialog_open = selected is not None and selected in full.charges and st.session_state.get(CLOSED_KEY) != selected
    if not full.charges and not full.events:
        shell.empty_state("Nothing in " + month_word, " No charges or events fall in this month.")
    else:
        clicked = charge_map.render(
            model, key=f"charges_map_{year}_{month}", selected=selected, draggable=draggable, droppable=droppable,
            confirmable=confirmable, notes=notes, dim_others=dialog_open,
            announce=st.session_state.pop(ANNOUNCE_KEY, None), focus=st.session_state.pop(FOCUS_KEY, None))
        if clicked:
            _handle(clicked, rerun=True)

    # --- Bulk confirm: Strong match + Probable only, never weak guesses
    if can_act:
        bulk = cl.bulk_ids(model, my_ids)
        weak = cl.weak_ids(model, my_ids)
        summary_ = cl.bulk_summary(model, bulk)
        noun = "strong & probable match" + ("" if len(bulk) == 1 else "es")
        label = (f"Confirm {len(bulk)} {noun} · ${summary_['total']:,.0f} · {scope_label} · {month_word}"
                 if bulk else "No strong or probable matches to confirm")
        if st.button(label, disabled=not bulk, key="charges_bulk_ask", icon=":material/done_all:"):
            st.session_state[BULK_KEY] = True
        if st.session_state.get(BULK_KEY) and bulk:
            by_status = ", ".join(f"{n} {name} (${amt:,.0f})" for name, (n, amt) in summary_["by_tier"].items())
            by_committee = ", ".join(f"{name} {n} (${amt:,.0f})" for name, (n, amt) in summary_["by_committee"].items())
            shell.notify("info", f"Confirm {len(bulk)} links worth ${summary_['total']:,.0f} in {month_word}? "
                                 f"By status: {by_status}. By committee: {by_committee}. "
                                 + (f"Weak guesses ({len(weak)}) are left for you to check one by one. " if weak else "")
                                 + "A confirmed link counts as what the event cost, so only do this once you've looked.")
            yes, no, _ = st.columns([1.2, 1, 4])
            if yes.button("Yes, confirm them", type="primary", key="charges_bulk_yes"):
                st.session_state.pop(BULK_KEY, None)
                _confirm(bulk)
            if no.button("Cancel", key="charges_bulk_no"):
                st.session_state.pop(BULK_KEY, None)
                _rerun_part()
        elif not bulk:
            st.session_state.pop(BULK_KEY, None)

    # --- The selected charge: a dialog over the map
    shown = full.charges.get(selected) if selected is not None else None
    if st.session_state.get(FULL_RERUN_KEY):
        return   # a full rerun is already queued; don't open a dialog we are about to redraw
    if shown is None:
        shell.say("Click a charge to see why it was matched and to confirm it, say \"Not this event\", or link it."
                  + ("" if can_act else " You have view-only access, so there is nothing to change."), caption=True)
    elif st.session_state.get(CLOSED_KEY) != selected:
        _charge_dialog(selected)
    else:
        shell.say(f"Selected: {shown.label} · {charge_map._money(shown.amount)}. Click it again to reopen.", caption=True)


_charges_area()
if st.session_state.get(TOAST_KEY):
    _late = st.session_state.pop(TOAST_KEY)
    from streamlit import runtime as _rt
    if _rt.exists():   # (the headless test runner can't place a toast made outside the fragment)
        st.toast(_late)
if st.session_state.pop(FULL_RERUN_KEY, None):
    st.rerun()
