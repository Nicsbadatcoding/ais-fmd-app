"""
Charges drawn around events: the view model behind the Charges map.

A VP confirms or disputes the link between a charge and an event. To do that
quickly they need the charges laid out in time next to the events, with a line
between each charge and the event it paid for, and a clear difference between
a link a person confirmed, one the rules inferred, one that is only a
suggestion, and a charge with no event at all.

This module is the pure half: given the ledger, the calendar and the links, it
builds weeks, charge items, event items and the edges between them. It knows
nothing about Streamlit; `ui/charge_map.py` draws it and `views/EventCharges.py`
acts on it.

Link states of a charge:

  confirmed  a person confirmed it (or the treasurer linked it by hand)
  inferred   the rules linked it when history was seeded; nobody has checked
  suggested  not stored: `events.suggest_links` thinks it belongs to an event
  unlinked   no event

Privacy, the same rule as the Events page. `scope_ids` limits which charges
exist for this viewer (a VP: their committee's budget lines; None: all).
Every event in range is shown to everyone, but an event's money -- its
confirmed and inferred totals -- is only filled in for events the viewer may
see money for (`money_ids`: the viewer's own committee lines; None: all).
A VP's own charge linked to another committee's event still draws its line
(it is their charge) but that event shows no totals.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta

import pandas as pd

from ..config import categories
from . import event_ideas, event_recommender
from . import events as events_domain

CONFIRMED, INFERRED, SUGGESTED, UNLINKED = "confirmed", "inferred", "suggested", "unlinked"
STATES = (CONFIRMED, INFERRED, SUGGESTED, UNLINKED)

# The filter chips on the Charges page.
FILTER_REVIEW, FILTER_CONFIRMED, FILTER_ALL = "review", "confirmed", "all"
FILTERS = (FILTER_REVIEW, FILTER_CONFIRMED, FILTER_ALL)
_REVIEW_STATES = (INFERRED, SUGGESTED, UNLINKED)


@dataclass(frozen=True)
class ChargeItem:
    id: int
    day: date                    # the day the money was spent (events.spend_day)
    amount: float                # positive dollars spent
    label: str                   # the tidy merchant name
    details: str                 # the bank's description, as is
    committee_id: int | None     # the committee the charge is booked to today
    category: str                # "Membership · Meeting Food": committee line + purpose
    color_key: int | None        # committee id; the UI turns it into a colour at draw time
    state: str
    event_id: int | None = None
    confidence: float | None = None   # 0-1, inferred links only
    confidence_label: str | None = None   # "High" / "Medium" / "Low" for an inferred or suggested link
    reason: str | None = None
    week: date | None = None
    likely: bool = False         # a tier-2 inferred link ("Likely: ..."): weaker evidence


@dataclass(frozen=True)
class EventItem:
    id: int
    day: date
    title: str
    committee_id: int | None
    committee: str
    color_key: int | None
    attendance: int | None
    location: str | None
    week: date
    money_visible: bool
    confirmed_total: float | None   # None when this viewer may not see this event's money
    inferred_total: float | None
    confirmed_count: int = 0
    inferred_count: int = 0


@dataclass(frozen=True)
class Edge:
    charge_id: int
    event_id: int
    state: str   # confirmed | inferred | suggested


@dataclass(frozen=True)
class Week:
    start: date
    label: str
    charge_ids: tuple[int, ...]
    event_ids: tuple[int, ...]


@dataclass(frozen=True)
class ViewModel:
    start: date
    end: date
    weeks: tuple[Week, ...]
    charges: dict[int, ChargeItem] = field(default_factory=dict)
    events: dict[int, EventItem] = field(default_factory=dict)
    edges: tuple[Edge, ...] = ()

    def counts(self) -> dict[str, int]:
        found = {state: 0 for state in STATES}
        for charge in self.charges.values():
            found[charge.state] += 1
        return found


# --- Time sections ---------------------------------------------------------------

def week_start(day: date) -> date:
    """The Monday of `day`'s week."""
    return day - timedelta(days=day.weekday())


def week_label(start: date) -> str:
    """'Week of Sep 8'. No %-d: Windows' strftime rejects it."""
    return f"Week of {start:%b} {start.day}"


def month_range(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    following = date(year + (month == 12), month % 12 + 1, 1)
    return first, following - timedelta(days=1)


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def default_month(
    transactions: pd.DataFrame, events: pd.DataFrame, today: date | None = None
) -> tuple[int, int]:
    """
    The current month, or the most recent month with anything in it when this
    one is empty (the start of a month, before anything has posted).
    """
    today = today or date.today()
    days: list[date] = []
    if events is not None and not events.empty:
        days += [d for d in pd.to_datetime(events["event_date"], errors="coerce").dt.date if pd.notna(d)]
    if transactions is not None and not transactions.empty:
        days += [d for d in pd.to_datetime(transactions["transaction_date"], errors="coerce").dt.date if pd.notna(d)]
    if not days or any((d.year, d.month) == (today.year, today.month) for d in days):
        return today.year, today.month
    past = [d for d in days if d <= today]
    pick = max(past) if past else min(days)
    return pick.year, pick.month


def months_with_data(transactions: pd.DataFrame, events: pd.DataFrame) -> list[tuple[int, int]]:
    found: set[tuple[int, int]] = set()
    for frame, column in ((events, "event_date"), (transactions, "transaction_date")):
        if frame is not None and not frame.empty:
            for d in pd.to_datetime(frame[column], errors="coerce").dropna():
                found.add((d.year, d.month))
    return sorted(found)


# --- The view model --------------------------------------------------------------

def _int_or_none(value) -> int | None:
    number = pd.to_numeric(value, errors="coerce")
    return None if pd.isna(number) else int(number)


def is_calendar_note(title) -> bool:
    """Calendar notes (VP Apps Close, breaks, e-board) are not events anyone spends on."""
    text = str(title or "")
    return bool(event_recommender._NOT_EVENT.search(text) or event_ideas._NOT_EVENTS.search(text))


def _suggest(tx: pd.DataFrame, ev: pd.DataFrame, ln: pd.DataFrame, committees, money_ids) -> dict[int, events_domain.Suggestion]:
    """
    Rule suggestions, never to a calendar note, and to the charge's own
    committee's events. A charge with none of those nearby may be pointed at
    another committee's event only when the match is High confidence, and
    never for a VP (`money_ids` set).
    """
    out: dict[int, events_domain.Suggestion] = {}
    if tx.empty or ev.empty:
        return out
    real = ev[~ev["title"].map(is_calendar_note)]
    if real.empty:
        return out
    owner = tx["budget_category"].map(categories.current_committee_id)
    ev_committee = pd.to_numeric(real["committee_id"], errors="coerce")
    for cid in {c for c in owner if c is not None and not pd.isna(c)}:
        group = tx[owner == cid]
        same = real[ev_committee == cid]
        for s in events_domain.suggest_links(group, same, ln, committees):
            out[s.transaction_id] = s
    if money_ids is None:
        rest = tx[~tx["transactionid"].isin(out)]
        for s in events_domain.suggest_links(rest, real, ln, committees):
            if s.confidence == events_domain.HIGH:
                out[s.transaction_id] = s
    return out


def category_label(budget_category, purpose) -> str:
    """'Membership · Meeting Food': the committee line and the purpose the app categorized it to."""
    committee = categories.committee_name(budget_category)
    retired = categories.retired_purpose(budget_category)
    what = str(purpose).strip() if purpose is not None and not pd.isna(purpose) and str(purpose).strip() else (retired or "")
    if committee and what and what.lower() != committee.lower():
        return f"{committee} · {what}"
    return committee or what or "Uncategorized"


def confidence_label(value: float | None) -> str | None:
    if value is None or pd.isna(value):
        return None
    return events_domain.HIGH if value >= 0.8 else events_domain.MEDIUM if value >= 0.5 else events_domain.LOW


def build(
    transactions: pd.DataFrame,
    events: pd.DataFrame,
    links: pd.DataFrame,
    start: date,
    end: date,
    *,
    committees: pd.DataFrame | None = None,
    scope_ids: set[int] | None = None,
    money_ids: set[int] | None = None,
    include_suggestions: bool = True,
) -> ViewModel:
    """
    Weeks, charges, events and edges for charges and events dated `start`..`end`.

    A charge outside the range that is linked to an event inside it (a card
    that posted the week before) is included in its own earlier week, and so is
    an event outside the range that an in-range charge is linked to, so no
    line ever points at nothing.
    """
    committee_names = (
        dict(zip(committees["CommitteeID"].astype(int), committees["Committee_Name"].astype(str)))
        if committees is not None and not committees.empty and "CommitteeID" in committees else {}
    )
    tx = transactions if transactions is not None else pd.DataFrame()
    if not tx.empty and scope_ids is not None:
        tx = tx[pd.to_numeric(tx["budget_category"], errors="coerce").isin(scope_ids)]
    ev = events if events is not None else pd.DataFrame()
    ln = links if links is not None else pd.DataFrame()

    # Events by id, with their day.
    event_rows: dict[int, dict] = {}
    for row in ev.to_dict("records"):
        day = pd.to_datetime(row.get("event_date"), errors="coerce")
        if pd.isna(day):
            continue
        row["_day"] = day.date()
        event_rows[int(row["event_id"])] = row

    # Charges: spending only, with its spend day; ledger buckets (dues, transfers)
    # are not event money unless somebody linked them.
    link_by_tx: dict[int, dict] = {}
    for row in ln.to_dict("records"):
        link_by_tx[int(row["transaction_id"])] = row
    charge_rows: dict[int, dict] = {}
    for row in tx.to_dict("records"):
        amount = pd.to_numeric(row.get("amount"), errors="coerce")
        tid = _int_or_none(row.get("transactionid"))
        posted = pd.to_datetime(row.get("transaction_date"), errors="coerce")
        if tid is None or pd.isna(amount) or amount >= 0 or pd.isna(posted):
            continue
        cid = categories.current_committee_id(row.get("budget_category"))
        ledger = cid in categories.COMMITTEE_BY_ID and categories.COMMITTEE_BY_ID[cid].kind == "ledger"
        if ledger and tid not in link_by_tx:
            continue
        row["_day"] = events_domain.spend_day(row.get("details"), posted.date())
        row["_amount"] = float(-amount)
        charge_rows[tid] = row

    suggestions: dict[int, events_domain.Suggestion] = {}
    if include_suggestions and charge_rows and event_rows:
        scoped_tx = tx[tx["transactionid"].isin(charge_rows)]
        allowed_events = (
            ev if money_ids is None
            else ev[pd.to_numeric(ev["committee_id"], errors="coerce").isin(money_ids)]
        )
        suggestions = _suggest(scoped_tx, allowed_events, ln, committees, money_ids)

    # Which charges and events are in the picture.
    linked_events = {int(l["event_id"]) for tid, l in link_by_tx.items() if tid in charge_rows}
    in_range_events = {eid for eid, row in event_rows.items() if start <= row["_day"] <= end
                       and (eid in linked_events or not is_calendar_note(row.get("title")))}
    in_range_charges = {tid for tid, row in charge_rows.items() if start <= row["_day"] <= end}
    for tid in list(charge_rows):
        link = link_by_tx.get(tid)
        if link and int(link["event_id"]) in in_range_events:
            in_range_charges.add(tid)
    shown_events = set(in_range_events)
    for tid in in_range_charges:
        link = link_by_tx.get(tid)
        suggestion = suggestions.get(tid)
        target = int(link["event_id"]) if link else (suggestion.event_id if suggestion else None)
        if target in event_rows:
            shown_events.add(target)

    # Event totals come from every in-scope link, in range or not.
    totals: dict[int, dict[str, float]] = {}
    for tid, link in link_by_tx.items():
        row = charge_rows.get(tid)
        if row is None:
            continue
        slot = totals.setdefault(int(link["event_id"]), {CONFIRMED: 0.0, INFERRED: 0.0, "nc": 0, "ni": 0})
        kind = INFERRED if _link_state(link) == INFERRED else CONFIRMED
        slot[kind] += row["_amount"]
        slot["nc" if kind == CONFIRMED else "ni"] += 1

    charges: dict[int, ChargeItem] = {}
    edges: list[Edge] = []
    for tid in sorted(in_range_charges):
        row = charge_rows[tid]
        link = link_by_tx.get(tid)
        suggestion = suggestions.get(tid)
        event_id = confidence = reason = label = None
        likely = False
        if link and int(link["event_id"]) in event_rows:
            state = _link_state(link)
            event_id = int(link["event_id"])
            confidence = None if pd.isna(pd.to_numeric(link.get("confidence"), errors="coerce")) \
                else float(link["confidence"])
            reason = None if link.get("reason") is None or pd.isna(link.get("reason")) else str(link["reason"])
            label = confidence_label(confidence) if state == INFERRED else None
            if reason and reason.lower().startswith("likely:"):
                likely, reason = True, reason.split(":", 1)[1].strip()
        elif suggestion:
            state, event_id, reason, label = SUGGESTED, suggestion.event_id, suggestion.reason, suggestion.confidence
        else:
            state = UNLINKED
        cid = categories.current_committee_id(row.get("budget_category"))
        details = "" if row.get("details") is None or pd.isna(row.get("details")) else str(row["details"])
        charges[tid] = ChargeItem(
            id=tid, day=row["_day"], amount=row["_amount"], label=events_domain.purchase_label(details) or "Charge",
            details=details, committee_id=cid, category=category_label(row.get("budget_category"), row.get("purpose")),
            color_key=cid, state=state, event_id=event_id, confidence=confidence, confidence_label=label,
            reason=reason, week=week_start(row["_day"]), likely=likely,
        )
        if event_id is not None and state != UNLINKED:
            edges.append(Edge(tid, event_id, state))

    event_items: dict[int, EventItem] = {}
    for eid in sorted(shown_events):
        row = event_rows[eid]
        cid = _int_or_none(row.get("committee_id"))
        visible = money_ids is None or (cid is not None and cid in money_ids)
        slot = totals.get(eid, {CONFIRMED: 0.0, INFERRED: 0.0, "nc": 0, "ni": 0})
        attendance = _int_or_none(row.get("attendance"))
        location = row.get("location")
        event_items[eid] = EventItem(
            id=eid, day=row["_day"], title=str(row.get("title") or "Event"), committee_id=cid,
            committee=committee_names.get(cid, categories.committee_name(cid)) if cid is not None else "",
            color_key=cid, attendance=attendance,
            location=None if location is None or pd.isna(location) else str(location),
            week=week_start(row["_day"]), money_visible=visible,
            confirmed_total=slot[CONFIRMED] if visible else None,
            inferred_total=slot[INFERRED] if visible else None,
            confirmed_count=int(slot["nc"]) if visible else 0, inferred_count=int(slot["ni"]) if visible else 0,
        )

    return ViewModel(
        start=start, end=end, weeks=_weeks(start, end, charges, event_items),
        charges=charges, events=event_items,
        edges=tuple(e for e in edges if e.event_id in event_items),
    )


def _link_state(link: dict) -> str:
    status = link.get("status")
    return INFERRED if status is not None and not pd.isna(status) and str(status) != CONFIRMED else CONFIRMED


def _weeks(start: date, end: date, charges: dict[int, ChargeItem], events: dict[int, EventItem]) -> tuple[Week, ...]:
    starts = {charge.week for charge in charges.values()} | {event.week for event in events.values()}
    cursor = week_start(start)
    while cursor <= end:
        starts.add(cursor)
        cursor += timedelta(days=7)
    result = []
    for monday in sorted(starts):
        # Charges in date order, biggest first within a day; events in date order.
        charge_ids = sorted((c.id for c in charges.values() if c.week == monday),
                            key=lambda i: (charges[i].day, -charges[i].amount, i))
        event_ids = sorted((e.id for e in events.values() if e.week == monday), key=lambda i: (events[i].day, i))
        result.append(Week(monday, week_label(monday), tuple(charge_ids), tuple(event_ids)))
    return tuple(result)


# --- Filters and progress -------------------------------------------------------

def filtered(model: ViewModel, mode: str) -> ViewModel:
    """Keep the charges the filter chip asks for; edges follow the charges, events stay."""
    if mode == FILTER_ALL:
        return model
    keep = {
        i: c for i, c in model.charges.items()
        if (c.state in _REVIEW_STATES if mode == FILTER_REVIEW else c.state == CONFIRMED)
    }
    return replace(
        model, charges=keep, edges=tuple(e for e in model.edges if e.charge_id in keep),
        weeks=tuple(replace(w, charge_ids=tuple(i for i in w.charge_ids if i in keep)) for w in model.weeks),
    )


def progress(model: ViewModel) -> dict[str, int]:
    """
    The numbers for 'N of M charges confirmed . K need you'.

    `need_you` counts links someone has to look at (inferred or suggested);
    `unlinked` are charges with no event, which may be nothing to do with one.
    """
    counts = model.counts()
    return {
        "total": len(model.charges), "confirmed": counts[CONFIRMED],
        "need_you": counts[INFERRED] + counts[SUGGESTED], "inferred": counts[INFERRED],
        "suggested": counts[SUGGESTED], "unlinked": counts[UNLINKED],
    }


def inferred_ids(model: ViewModel, allowed: set[int] | None = None) -> list[int]:
    """Charges whose link is inferred, for 'Confirm all inferred in this view' (limited to `allowed` budget lines)."""
    return sorted(
        c.id for c in model.charges.values()
        if c.state == INFERRED and (allowed is None or (c.committee_id is not None and c.committee_id in allowed))
    )


def events_near(model: ViewModel, day: date, *, money_ids: set[int] | None, exclude: int | None = None,
                within: int = 30) -> list[EventItem]:
    """Events a charge may be linked to: money-visible for the viewer, within a month of `day`, closest first."""
    near = [
        e for e in model.events.values()
        if (money_ids is None or (e.committee_id is not None and e.committee_id in money_ids))
        and abs((e.day - day).days) <= within and e.id != exclude
    ]
    return sorted(near, key=lambda e: (abs((e.day - day).days), e.day, e.id))
