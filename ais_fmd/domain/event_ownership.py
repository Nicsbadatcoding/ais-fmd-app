"""
Which committee runs each kind of event, from how its spending was categorized
(2026-12-01).

No new rules about titles: the schedule's Audience/Owner guess
(`events.infer_committee`) is only the fallback. The evidence is the money the
treasurer already categorized -- the charges linked to each event of a kind, folded to today's committees with
`categories.current_committee_id` (so Meeting Food, line 8, counts as
Operations, whose card buys GBM food). The evidence is the charges linked to
each event (confirmed count fully, inferred at 0.6), with a purpose that names
a retired line read as that line. Ledger lines are ignored.

A kind goes to the committee with the largest share of that spending when the
share is clear (>= 50%) and there is enough of it (>= 3 events with spending).
Otherwise the schedule's guess stands.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from ..config.categories import COMMITTEE_BY_ID, KIND_COMMITTEE, PURPOSE_COMMITTEE, RETIRED_LINES, current_committee_id
from .event_ideas import event_kind

NOT_EVENT_LINES = {1, 2, 3, 11, 12, 17}   # dues, treasury, transfers, sponsorship, overhead, refunds
MIN_SHARE = 0.5
MIN_EVENTS = 3
RECENT_DAYS = 2 * 365   # recent years only (2026-12-01)
KEEP_SCHEDULE_SHARE = 0.35


@dataclass(frozen=True)
class Owner:
    committee_id: int
    share: float
    events_with_spend: int
    shares: tuple = ()   # ((committee_id, share), ...) for every committee that paid

    @property
    def basis(self) -> str:
        name = getattr(COMMITTEE_BY_ID.get(self.committee_id), "name", str(self.committee_id))
        return f"{name}'s budget paid {self.share:.0%} of what past ones cost"


def charge_committee(category, purpose) -> int | None:
    """Today's committee for a charge: a purpose naming a retired line wins
    (a folded "Meeting Food" charge belongs to Operations), else its line."""
    text = str(purpose or "").strip().lower()
    if text in PURPOSE_COMMITTEE:
        return PURPOSE_COMMITTEE[text]
    for line, (_, name) in RETIRED_LINES.items():
        if text == name.lower():
            return current_committee_id(line)
    return current_committee_id(category)


def kind_owners(events: pd.DataFrame, transactions: pd.DataFrame, links: pd.DataFrame,
                *, today: date | None = None) -> dict[str, Owner]:
    """kind -> Owner, from the categorized charges linked to that kind's events in the last two years."""
    if any(frame is None or frame.empty for frame in (events, transactions, links)):
        return {}
    since = (today or date.today()) - timedelta(days=RECENT_DAYS)
    events = events[pd.to_datetime(events["event_date"], errors="coerce").dt.date >= since]
    spend = transactions[["transactionid", "amount", "budget_category", "purpose"]].copy()
    spend["amount"] = -pd.to_numeric(spend["amount"], errors="coerce")
    spend = spend[(spend["amount"] > 0) & ~spend["budget_category"].isin(NOT_EVENT_LINES)]
    spend["committee"] = [charge_committee(c, p) for c, p in zip(spend["budget_category"], spend["purpose"])]
    joined = links.merge(spend, left_on="transaction_id", right_on="transactionid")
    weight = joined.get("status", pd.Series("confirmed", index=joined.index)).eq("confirmed").map({True: 1.0, False: 0.6})
    joined["weighted"] = joined["amount"] * weight
    kinds = events.set_index("event_id")["title"].map(lambda t: event_kind(t)[0])
    joined["kind"] = joined["event_id"].map(kinds)
    joined = joined[joined["kind"].notna() & joined["committee"].notna()]
    owners = {}
    for kind, group in joined.groupby("kind"):
        by = group.groupby("committee")["weighted"].sum()
        if by.sum() <= 0 or group["event_id"].nunique() < MIN_EVENTS:
            continue
        committee = int(by.idxmax())
        share = float(by.max() / by.sum())
        if share >= MIN_SHARE:
            shares = tuple((int(c), float(v / by.sum())) for c, v in by.items())
            owners[kind] = Owner(committee, share, int(group["event_id"].nunique()), shares)
    return owners


def assign(events: pd.DataFrame, owners: dict[str, Owner]) -> pd.DataFrame:
    """`events` with committee_id replaced by the owner of its kind, where one is known."""
    out = events.copy()
    for index, title in out["title"].items():
        kind, _ = event_kind(title)
        if kind in KIND_COMMITTEE:  # a treasurer ruling outranks the spending evidence
            out.at[index, "committee_id"] = KIND_COMMITTEE[kind]
            continue
        owner = owners.get(kind)
        if owner is None:
            continue
        # The schedule's own committee stands while it still pays a real share:
        # a workshop with GBM-style food is still Professional Development's.
        current = out.at[index, "committee_id"]
        kept = dict(owner.shares).get(int(current), 0.0) if not pd.isna(current) else 0.0
        if kept < KEEP_SCHEDULE_SHARE:
            out.at[index, "committee_id"] = owner.committee_id
    return out
