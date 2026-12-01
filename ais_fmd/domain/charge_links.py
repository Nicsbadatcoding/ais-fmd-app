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

import re
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

import pandas as pd

from ..config import categories
from . import event_ideas, event_recommender
from . import events as events_domain

CONFIRMED, INFERRED, SUGGESTED, UNLINKED = "confirmed", "inferred", "suggested", "unlinked"
STATES = (CONFIRMED, INFERRED, SUGGESTED, UNLINKED)

# One vocabulary for how sure a link is (council #7): used on boxes, list, dialog, legend, filters.
T_CONFIRMED, T_STRONG, T_PROBABLE, T_WEAK, T_SUGGESTION, T_NONE = (
    "confirmed", "strong", "probable", "weak", "suggestion", "none")
TIERS = (T_CONFIRMED, T_STRONG, T_PROBABLE, T_WEAK, T_SUGGESTION, T_NONE)
TIER_WORDS = {T_CONFIRMED: "Confirmed", T_STRONG: "Strong match", T_PROBABLE: "Probable", T_WEAK: "Weak guess",
              T_SUGGESTION: "Suggestion", T_NONE: "Not on an event"}
# A text glyph so the state never depends on colour alone.
TIER_GLYPHS = {T_CONFIRMED: "\u2713", T_STRONG: "\u2248", T_PROBABLE: "\u2248", T_WEAK: "?", T_SUGGESTION: "\u2026",
               T_NONE: "\u2013"}
STRONG_AT, PROBABLE_AT = 0.85, 0.5
UNCONFIRMED_TIERS = (T_STRONG, T_PROBABLE, T_WEAK)   # stored by the rules, nobody has checked
BULK_TIERS = (T_STRONG, T_PROBABLE)                   # what "confirm all" may touch: never weak guesses


def tier_of(charge: "ChargeItem") -> str:
    """confirmed -> Confirmed; inferred 0.85+ Strong match, 0.5-0.85 Probable, below (or "Likely:") Weak guess."""
    if charge.state == CONFIRMED:
        return T_CONFIRMED
    if charge.state == SUGGESTED:
        return T_SUGGESTION
    if charge.state == UNLINKED:
        return T_NONE
    if charge.likely or (charge.confidence is not None and charge.confidence < PROBABLE_AT):
        return T_WEAK
    if charge.confidence is not None and charge.confidence >= STRONG_AT:
        return T_STRONG
    return T_PROBABLE


def plural(n: int, word: str, many: str | None = None) -> str:
    """'1 charge', '3 charges' (never 'charge(s)')."""
    return f"{n:,} {word if n == 1 else (many or word + 's')}"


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
    score: float | None = None   # rule score of a suggestion (tooltip only)
    rejected_event_id: int | None = None   # an event the VP said this charge is NOT for (still waiting on the treasurer)
    rejected_at: str | None = None

    @property
    def tier(self) -> str:
        return tier_of(self)

    @property
    def word(self) -> str:
        return TIER_WORDS[self.tier]

    @property
    def match_score(self) -> float | None:
        return self.confidence if self.confidence is not None else self.score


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
    The current month, or the most recent month with charges in it when this
    one has none yet (the start of a month, before anything has posted).
    Charges decide it, not events: a month with only upcoming events and no
    charges has nothing to confirm (2026-12-01). Events are the fallback.
    """
    today = today or date.today()
    days: list[date] = []
    if transactions is not None and not transactions.empty:
        days += [d for d in pd.to_datetime(transactions["transaction_date"], errors="coerce").dt.date if pd.notna(d)]
    if not days and events is not None and not events.empty:
        days += [d for d in pd.to_datetime(events["event_date"], errors="coerce").dt.date if pd.notna(d)]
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


def _suggest_avoiding(group: pd.DataFrame, events: pd.DataFrame, ln: pd.DataFrame, committees,
                      rejected: set[tuple[int, int]]) -> list[events_domain.Suggestion]:
    """suggest_links, but a (charge, event) pair somebody disputed is never offered again: the next-best event is."""
    found = events_domain.suggest_links(group, events, ln, committees)
    if not rejected:
        return found
    out = []
    for s in found:
        if (s.transaction_id, s.event_id) not in rejected:
            out.append(s)
            continue
        banned = {eid for tid, eid in rejected if tid == s.transaction_id}
        again = events_domain.suggest_links(group[group["transactionid"] == s.transaction_id],
                                            events[~events["event_id"].isin(banned)], ln, committees)
        out.extend(a for a in again if (a.transaction_id, a.event_id) not in rejected)
    return out


def _suggest(tx: pd.DataFrame, ev: pd.DataFrame, ln: pd.DataFrame, committees, money_ids,
             rejected: set[tuple[int, int]] | None = None) -> dict[int, events_domain.Suggestion]:
    """
    Rule suggestions, never to a calendar note, and to the charge's own
    committee's events. A charge with none of those nearby may be pointed at
    another committee's event only when the match is High confidence, and
    never for a VP (`money_ids` set).
    """
    out: dict[int, events_domain.Suggestion] = {}
    rejected = rejected or set()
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
        for s in _suggest_avoiding(group, same, ln, committees, rejected):
            out[s.transaction_id] = s
    if money_ids is None:
        rest = tx[~tx["transactionid"].isin(out)]
        for s in _suggest_avoiding(rest, real, ln, committees, rejected):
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
    rejections: pd.DataFrame | None = None,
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

    # Disputed (charge, event) pairs: never suggested again; the latest one per charge is shown on its box.
    rejected_pairs: set[tuple[int, int]] = set()
    rejected_latest: dict[int, tuple[int, str | None]] = {}
    if rejections is not None and not rejections.empty:
        for r in rejections.to_dict("records"):
            t, e = _int_or_none(r.get("transaction_id")), _int_or_none(r.get("event_id"))
            if t is None or e is None:
                continue
            rejected_pairs.add((t, e))
            at = r.get("rejected_at")
            rejected_latest[t] = (e, None if at is None or pd.isna(at) else str(at))

    suggestions: dict[int, events_domain.Suggestion] = {}
    if include_suggestions and charge_rows and event_rows:
        scoped_tx = tx[tx["transactionid"].isin(charge_rows)]
        allowed_events = (
            ev if money_ids is None
            else ev[pd.to_numeric(ev["committee_id"], errors="coerce").isin(money_ids)]
        )
        suggestions = _suggest(scoped_tx, allowed_events, ln, committees, money_ids, rejected_pairs)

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
        score = None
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
            score = suggestion.score
        else:
            state = UNLINKED
        cid = categories.current_committee_id(row.get("budget_category"))
        details = "" if row.get("details") is None or pd.isna(row.get("details")) else str(row["details"])
        charges[tid] = ChargeItem(
            id=tid, day=row["_day"], amount=row["_amount"], label=events_domain.purchase_label(details) or "Charge",
            details=details, committee_id=cid, category=category_label(row.get("budget_category"), row.get("purpose")),
            color_key=cid, state=state, event_id=event_id, confidence=confidence, confidence_label=label,
            reason=reason, week=week_start(row["_day"]), likely=likely, score=score,
            rejected_event_id=rejected_latest[tid][0] if tid in rejected_latest and state != CONFIRMED else None,
            rejected_at=rejected_latest[tid][1] if tid in rejected_latest and state != CONFIRMED else None,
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


# --- One-click and bulk confirm ----------------------------------------------------

def _allowed(charge: ChargeItem, allowed: set[int] | None) -> bool:
    return allowed is None or (charge.committee_id is not None and charge.committee_id in allowed)


def bulk_ids(model: ViewModel, allowed: set[int] | None = None) -> list[int]:
    """Strong matches and Probables only, in the viewer's own budget lines. Weak guesses are never in here."""
    return sorted(c.id for c in model.charges.values() if c.tier in BULK_TIERS and _allowed(c, allowed))


def weak_ids(model: ViewModel, allowed: set[int] | None = None) -> list[int]:
    return sorted(c.id for c in model.charges.values() if c.tier == T_WEAK and _allowed(c, allowed))


def week_strong_ids(model: ViewModel, week: Week, allowed: set[int] | None = None) -> list[int]:
    """Strong matches dated in this week (for "Confirm this week's strong matches (n)")."""
    return [i for i in week.charge_ids if i in model.charges and model.charges[i].tier == T_STRONG
            and _allowed(model.charges[i], allowed)]


def bulk_summary(model: ViewModel, ids: list[int], names: dict[int, str] | None = None) -> dict:
    """Count and dollars of `ids`, split by status word and by committee, for the confirm step."""
    by_tier: dict[str, list] = {}
    by_committee: dict[str, list] = {}
    total = 0.0
    for i in ids:
        c = model.charges[i]
        total += c.amount
        committee = (names or {}).get(c.committee_id) or categories.committee_name(c.committee_id) or "Other"
        for bucket, key in ((by_tier, TIER_WORDS[c.tier]), (by_committee, committee)):
            slot = bucket.setdefault(key, [0, 0.0])
            slot[0] += 1
            slot[1] += c.amount
    return {"count": len(ids), "total": total,
            "by_tier": {k: (v[0], v[1]) for k, v in by_tier.items()},
            "by_committee": {k: (v[0], v[1]) for k, v in by_committee.items()}}


def confirmed_cost_count(model: ViewModel, event_id: int | None) -> int | None:
    """How many confirmed costs the event has once one more charge is confirmed; None if its money isn't visible."""
    event = model.events.get(event_id) if event_id is not None else None
    if event is None or not event.money_visible:
        return None
    return event.confirmed_count + 1


# --- The money picture -------------------------------------------------------------

def money_picture(model: ViewModel) -> dict[str, tuple[float, int]]:
    """
    Dollars and counts for the month, never mixing confirmed with the rest:
    confirmed / not yet confirmed (strong + probable + weak) / suggestions / not on an event.
    """
    out = {"confirmed": [0.0, 0], "unconfirmed": [0.0, 0], "suggestion": [0.0, 0], "none": [0.0, 0]}
    for c in model.charges.values():
        key = {T_CONFIRMED: "confirmed", T_SUGGESTION: "suggestion", T_NONE: "none"}.get(c.tier, "unconfirmed")
        out[key][0] += c.amount
        out[key][1] += 1
    return {k: (v[0], v[1]) for k, v in out.items()}


def committee_table(model: ViewModel, today: date, names: dict[int, str] | None = None) -> list[dict]:
    """One row per committee for the treasurer: confirmed $, not yet confirmed $, charges to review, oldest unconfirmed (days)."""
    rows: dict[int | None, dict] = {}
    for c in model.charges.values():
        row = rows.setdefault(c.committee_id, {"id": c.committee_id, "confirmed": 0.0, "unconfirmed": 0.0,
                                               "review": 0, "oldest": None})
        if c.tier == T_CONFIRMED:
            row["confirmed"] += c.amount
            continue
        row["review"] += 1
        if c.tier in UNCONFIRMED_TIERS:
            row["unconfirmed"] += c.amount
        age = (today - c.day).days
        row["oldest"] = age if row["oldest"] is None else max(row["oldest"], age)
    for row in rows.values():
        row["name"] = (names or {}).get(row["id"]) or categories.committee_name(row["id"]) or "Other"
    return sorted(rows.values(), key=lambda r: (-r["unconfirmed"], r["name"]))


def age_text(stamp, today: date) -> str:
    """'today', '1 day ago', '12 days ago' for a stored timestamp (anything pandas can read)."""
    when = pd.to_datetime(stamp, errors="coerce")
    if pd.isna(when):
        return ""
    days = max(0, (today - when.date()).days)
    return "today" if days == 0 else f"{plural(days, 'day')} ago"


# --- Why, and the other events nearby ----------------------------------------------

def plain_why(reason: str | None, event_title: str | None, *, committee: str | None = None, likely: bool = False) -> str:
    """
    A plain sentence led by the strongest signal, from the rules' own reason text:
    'Paid the day after Semi-formal, already in your committee.'
    """
    title = event_title or "this event"
    text = (reason or "").strip().rstrip(".")
    if not text:
        return "No reason was recorded for this match."
    low = text.lower()
    parts: list[str] = []
    shared = re.search(r"[“\"](.+?)[”\"] is in the event", text)
    if shared:
        parts.append(f"“{shared.group(1)}” is in the event's name or place")
    if "same day" in low:
        parts.append(f"Paid the same day as {title}")
    else:
        m = re.search(r"(\d+) days? (before|after)", low)
        if m:
            n, way = int(m.group(1)), m.group(2)
            parts.append(f"Paid the day {way} {title}" if n == 1 else f"Paid {n} days {way} {title}")
        elif "reimbursed" in low:
            parts.append(f"A reimbursement paid soon after {title}")
    if "food purchase" in low:
        parts.append("looks like food for a food event")
    elif "bar or drinks" in low:
        parts.append("looks like a drinks purchase for a social")
    elif "venue or activity" in low:
        parts.append("a venue or activity charge")
    elif "printing" in low:
        parts.append("printing or design for this event")
    if "already categorized" in low:
        parts.append("already in your committee" if committee is None else f"already in {committee}")
    if not parts:
        parts = [text]
    sentence = ", ".join([parts[0], *[x[:1].lower() + x[1:] if not x[:2].isupper() else x for x in parts[1:]]])
    sentence = sentence[:1].upper() + sentence[1:]
    if likely:
        sentence += " (weaker evidence)"
    return sentence + "."


def runner_ups(
    transactions: pd.DataFrame, charge_id: int, events: pd.DataFrame, committees: pd.DataFrame | None = None,
    *, exclude_event: int | None = None, rejected: pd.DataFrame | None = None, allowed_event_ids: set[int] | None = None,
    limit: int = 2, minimum: float = 0.5,
) -> list[tuple[int, float]]:
    """Up to `limit` other events this charge might belong to, best score first: [(event_id, score)]. Disputed pairs never appear."""
    if transactions is None or transactions.empty or events is None or events.empty:
        return []
    rows = transactions[transactions["transactionid"] == charge_id]
    if rows.empty:
        return []
    txn = rows.iloc[0].to_dict()
    posted = pd.to_datetime(txn.get("transaction_date"), errors="coerce")
    if pd.isna(posted):
        return []
    txn["_day"] = events_domain.spend_day(txn.get("details"), posted.date())
    names = (dict(zip(committees["CommitteeID"].astype(int), committees["Committee_Name"].astype(str)))
             if committees is not None and not committees.empty and "CommitteeID" in committees else {})
    banned: set[int] = set()
    if rejected is not None and not rejected.empty:
        banned = {int(e) for t, e in zip(rejected["transaction_id"], rejected["event_id"]) if int(t) == int(charge_id)}
    scored = []
    for event in events.to_dict("records"):
        eid = int(event["event_id"])
        if eid == exclude_event or eid in banned or (allowed_event_ids is not None and eid not in allowed_event_ids):
            continue
        if is_calendar_note(event.get("title")):
            continue
        day = pd.to_datetime(event.get("event_date"), errors="coerce")
        if pd.isna(day):
            continue
        event["_day"] = day.date()
        score, _ = events_domain._score(txn, event, names)
        if score >= minimum:
            scored.append((eid, round(score, 2)))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:limit]
