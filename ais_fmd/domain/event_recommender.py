"""
Event recommendations for a VP's semester plan (Events -> Plan, 2026-11-27).

From every past event a committee held (the club calendar, `events`) and the
charges tied to those events (`event_links`, confirmed or inferred), learn per
*kind* of event (`event_ideas.event_kind`: "GBM", "Tailgate", "Passport
outing"...):

  * how often it happens in a semester, and in which weeks of the term and on
    which weekday it usually falls;
  * how many people usually come;
  * what it costs, as a fixed part plus a per-head part when attendance and
    cost vary together enough to fit, else a plain average.

Then lay those kinds onto a target semester's dates as `Recommendation`s, and
fit them to a share of the committee's budget (default 80%, the rest left as
wiggle room for extra charges). Nothing here writes anything: a VP picks a
recommendation on the Plan view and only then is it saved as a planned event.

Money only ever comes from the transactions the caller passes in, so a VP's
recommendations are shaped by their own committee's spending alone.

Pure functions over DataFrames; no Streamlit, no database.

Input shapes (as the repositories return them):
  events        event_id, event_date (ISO text), title, start_time, location,
                committee_id, attendance, term_id
  links         transaction_id, event_id, status ('confirmed'|'inferred'),
                confidence (0-1 or None)
  transactions  transactionid, transaction_date, amount (negative = spend),
                budget_category
  terms         TermID, Semester ("Fall 2026"), start_date, end_date
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import pandas as pd

DEFAULT_BUDGET_SHARE = 0.8
# How much an inferred link counts toward a cost average, times its own
# confidence. A confirmed link counts 1.
INFERRED_WEIGHT = 0.6


@dataclass(frozen=True)
class KindProfile:
    """What one kind of event has looked like for one committee."""

    committee_id: int
    kind: str
    occurrences: int                 # past events of this kind
    semesters_seen: int              # distinct semesters it was held in
    per_semester: float              # typical count in a semester it was held
    typical_weeks: tuple[int, ...]   # weeks of the term (0 = first week), most common first
    typical_weekday: int             # 0 = Monday
    typical_start: str | None        # "18:30"
    typical_location: str | None
    median_attendance: int | None
    fixed_cost: float                # dollars per event regardless of headcount
    per_head_cost: float             # dollars per person
    cost_basis: str                  # "per-head fit" | "average" | "no spending data"
    costed_events: int               # events that had any linked spending
    confidence: float                # 0-1: more, confirmed, recent history -> higher
    last_held: date | None
    examples: tuple[str, ...] = ()   # recent past titles, newest first


@dataclass
class Recommendation:
    """One suggested event on a target semester's calendar."""

    key: str                          # stable across reruns: "committee|semester|kind|n"
    committee_id: int
    semester: str
    kind: str
    title: str
    event_date: date
    start_time: str | None
    location: str | None
    expected_attendance: int | None
    fixed_cost: float
    per_head_cost: float
    reason: str                       # plain English, e.g. "Held 6 times in 4 semesters, usually week 3 on Wednesday"
    confidence: float
    priority: float                   # higher = keep first when the budget is tight
    within_budget: bool = True        # set by fit_to_budget
    profile: KindProfile | None = None

    @property
    def estimated_cost(self) -> float:
        return estimate_cost(self.fixed_cost, self.per_head_cost, self.expected_attendance)

    def as_planned_event(self) -> dict:
        """The dict `repositories.save_planned_event` takes, for when a VP picks this."""
        return {
            "event_date": self.event_date.isoformat(),
            "title": self.title,
            "kind": self.kind,
            "estimated_cost": round(self.estimated_cost, 2),
            "expected_attendance": self.expected_attendance,
            "start_time": self.start_time,
            "location": self.location,
            "fixed_cost": round(self.fixed_cost, 2),
            "per_head_cost": round(self.per_head_cost, 2),
            "source": "suggested",
            "suggestion_key": self.key,
            "note": self.reason[:200],
        }


@dataclass
class BudgetFit:
    budget: float                     # the committee's semester budget (0 when none is set)
    share: float                      # 0-1, the part planned events should fill
    target: float                     # budget * share
    planned: float                    # cost of events already planned (picked or manual)
    suggested: float                  # cost of recommendations that fit
    buffer: float                     # budget - target: wiggle room for extra charges
    remaining: float                  # target - planned - suggested (may be negative)
    recommendations: list[Recommendation] = field(default_factory=list)


def estimate_cost(fixed_cost: float, per_head_cost: float, attendance: int | None) -> float:
    """fixed + per_head * attendance; attendance None counts as 0 people."""
    raise NotImplementedError


def build_profiles(
    events: pd.DataFrame,
    links: pd.DataFrame,
    transactions: pd.DataFrame,
    terms: pd.DataFrame,
    committee_id: int,
    *,
    today: date | None = None,
) -> list[KindProfile]:
    """Profiles of every kind of event `committee_id` has held before `today`, most held first."""
    raise NotImplementedError


def recommend(
    profiles: list[KindProfile],
    semester: str,
    window: tuple[date, date],
    *,
    planned: pd.DataFrame | None = None,
    dismissed: set[str] | frozenset[str] = frozenset(),
    club_events: pd.DataFrame | None = None,
) -> list[Recommendation]:
    """
    Lay each profile's usual count onto `semester` (dates inside `window`).

    `planned` (the committee's planned_events for this semester) removes
    recommendations already picked (matching suggestion_key) and avoids
    stacking a suggestion on a day the committee already has something;
    `dismissed` keys are left out; `club_events` (already on the club calendar
    that semester) are avoided as days where possible. Sorted by date.
    """
    raise NotImplementedError


def fit_to_budget(
    recommendations: list[Recommendation],
    budget: float | None,
    share: float = DEFAULT_BUDGET_SHARE,
    *,
    planned_cost: float = 0.0,
) -> BudgetFit:
    """
    Mark which recommendations fit in budget * share after what is already
    planned, keeping the highest-priority ones first. Never drops any: those
    that don't fit come back with within_budget False, so the page can still
    show them (greyer). No budget set -> everything fits and target is 0.
    """
    raise NotImplementedError
