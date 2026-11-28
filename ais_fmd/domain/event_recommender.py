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

import math
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from statistics import median

import pandas as pd

from ..config.vp_committees import budget_ids_for
from .event_ideas import GAME_KINDS, event_kind, guess_window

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
    last_semester: str | None = None  # semester of last_held ("Fall 2026")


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
    """fixed + per_head * attendance; attendance None counts as 0 people. Never negative."""
    people = 0 if attendance is None or pd.isna(attendance) else float(attendance)
    return max(0.0, float(fixed_cost or 0) + float(per_head_cost or 0) * people)


# --- Helpers ----------------------------------------------------------------------

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MAX_EXAMPLES = 4
_MIN_FIT_EVENTS = 3
_MIN_ATTENDANCE_CV = 0.15
_CONFIDENCE_CAP = 0.95


def _to_date(value: object) -> date | None:
    ts = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(ts) else ts.date()


def _season(day: date) -> str:
    if (day.month, day.day) < (5, 10):
        return "Spring"
    if (day.month, day.day) < (8, 12):
        return "Summer"
    return "Fall"


def _semester_lookup(terms: pd.DataFrame | None):
    """day -> (semester label, week-0 start date), from real terms or a guessed window."""
    spans: list[tuple[date, date, str]] = []
    if terms is not None and not terms.empty and {"Semester", "start_date", "end_date"} <= set(terms.columns):
        for row in terms.itertuples(index=False):
            start, end = _to_date(row.start_date), _to_date(row.end_date)
            if start and end and isinstance(row.Semester, str) and row.Semester:
                spans.append((start, end, row.Semester))

    def lookup(day: date) -> tuple[str, date]:
        for start, end, label in spans:
            if start <= day <= end:
                return label, start
        label = f"{_season(day)} {day.year}"
        window = guess_window(label)
        return label, window[0] if window else date(day.year, 1, 1)

    return lookup


def _mode(values: list, default=None):
    """Most common value; ties go to the one seen most recently (values are oldest first)."""
    values = [v for v in values if v is not None and not (isinstance(v, float) and pd.isna(v))]
    if not values:
        return default
    counts = Counter(values)
    best = max(counts.values())
    for value in reversed(values):
        if counts[value] == best:
            return value


def _clock(text: object) -> str | None:
    raw = " ".join(str(text or "").split())
    if not raw or raw.lower() in {"nan", "none", "nat"}:
        return None
    for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            return datetime.strptime(raw.upper(), fmt).strftime("%H:%M")
        except ValueError:
            continue
    return raw


def _clock_12h(text: str | None) -> str | None:
    if not text:
        return None
    try:
        parsed = datetime.strptime(text, "%H:%M")
    except ValueError:
        return text
    return parsed.strftime("%I:%M %p").lstrip("0")


def _round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _event_costs(events: pd.DataFrame, links: pd.DataFrame, transactions: pd.DataFrame,
                 committee_id: int) -> dict[object, tuple[float, float]]:
    """event_id -> (dollars spent, weight 0-1) from this committee's own budget lines only."""
    if links is None or links.empty or transactions is None or transactions.empty:
        return {}
    lines = {int(c) for c in budget_ids_for(committee_id)}
    spend = transactions[["transactionid", "amount", "budget_category"]].copy()
    spend["amount"] = pd.to_numeric(spend["amount"], errors="coerce")
    category = pd.to_numeric(spend["budget_category"], errors="coerce")
    spend = spend[(spend["amount"] < 0) & category.isin(lines)]
    if spend.empty:
        return {}
    cols = [c for c in ("transaction_id", "event_id", "status", "confidence") if c in links.columns]
    joined = links[cols].merge(spend, left_on="transaction_id", right_on="transactionid")
    joined = joined[joined["event_id"].isin(events["event_id"])].copy()
    if joined.empty:
        return {}
    if "confidence" in joined:
        confidence = pd.to_numeric(joined["confidence"], errors="coerce").fillna(0.5)
    else:
        confidence = pd.Series(0.5, index=joined.index)
    if "status" in joined:
        confirmed = joined["status"].astype(str).str.lower().eq("confirmed")
    else:
        confirmed = pd.Series(True, index=joined.index)
    joined["w"] = confirmed.astype(float) + (~confirmed).astype(float) * INFERRED_WEIGHT * confidence.clip(0, 1)
    joined["out"] = -joined["amount"]
    result: dict[object, tuple[float, float]] = {}
    for event_id, group in joined.groupby("event_id", sort=False):
        total = float(group["out"].sum())
        if total <= 0:
            continue
        result[event_id] = (total, float((group["out"] * group["w"]).sum() / total))
    return result


def _cost_model(costed: list[tuple[float, float, float | None]], median_att: int | None
                ) -> tuple[float, float, str]:
    """
    costed: (cost, weight, attendance or None). Returns (fixed, per_head, basis).

    "per-head fit": weighted least squares cost = a + b * attendance, a and b >= 0,
    used with >= 3 costed events of known attendance that vary (cv > 0.15) and a
    non-negative slope. Otherwise "average": the weighted mean cost, expressed as
    per_head = mean / median attendance with fixed 0 when attendance is known (so
    changing the headcount in the UI scales the cost), else as fixed = mean.
    """
    if not costed:
        return 0.0, 0.0, "no spending data"
    pts = [(c, max(w, 1e-6), a) for c, w, a in costed if a is not None and a > 0]
    if len(pts) >= _MIN_FIT_EVENTS:
        xs = [a for _, _, a in pts]
        mean_x = sum(xs) / len(xs)
        var = sum((x - mean_x) ** 2 for x in xs) / len(xs)
        if mean_x > 0 and math.sqrt(var) / mean_x > _MIN_ATTENDANCE_CV:
            sw = sum(w for _, w, _ in pts)
            xm = sum(w * a for _, w, a in pts) / sw
            ym = sum(w * c for c, w, _ in pts) / sw
            sxx = sum(w * (a - xm) ** 2 for _, w, a in pts)
            b = sum(w * (a - xm) * (c - ym) for c, w, a in pts) / sxx
            if b >= 0:
                a0 = ym - b * xm
                if a0 < 0:
                    a0 = 0.0
                    b = sum(w * a * c for c, w, a in pts) / sum(w * a * a for _, w, a in pts)
                return float(a0), float(b), "per-head fit"
    total_w = sum(max(w, 1e-6) for _, w, _ in costed)
    mean = sum(c * max(w, 1e-6) for c, w, _ in costed) / total_w
    if median_att:
        return 0.0, float(mean / median_att), "average"
    return float(mean), 0.0, "average"


def _confidence(occurrences: int, costed: int, weight_share: float, last: date, today: date) -> float:
    age = max(0, (today - last).days)
    recency = max(0.0, 1.0 - age / 730)
    value = (0.40 * min(1.0, occurrences / 6) + 0.25 * min(1.0, costed / 4)
             + 0.15 * weight_share + 0.20 * recency)
    return round(min(_CONFIDENCE_CAP, value), 3)


# --- Profiles ---------------------------------------------------------------------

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
    if events is None or events.empty or "committee_id" not in events.columns:
        return []
    today = today or date.today()
    mine = events[pd.to_numeric(events["committee_id"], errors="coerce") == int(committee_id)].copy()
    if mine.empty:
        return []
    mine["day"] = mine["event_date"].map(_to_date)
    mine = mine[mine["day"].notna()]
    mine = mine[mine["day"].map(lambda d: d < today)]
    if mine.empty:
        return []
    mine["kind"] = mine["title"].map(lambda t: event_kind(t)[0])
    mine = mine[mine["kind"].notna()].sort_values(["day", "event_id"], kind="stable")
    if mine.empty:
        return []

    lookup = _semester_lookup(terms)
    costs = _event_costs(mine, links, transactions, committee_id)
    profiles: list[KindProfile] = []

    for kind, group in mine.groupby("kind", sort=False):
        rows = []
        for r in group.to_dict("records"):
            label, start = lookup(r["day"])
            att = pd.to_numeric(r.get("attendance"), errors="coerce")
            att = None if pd.isna(att) or att <= 0 else float(att)
            cost, weight = costs.get(r["event_id"], (None, 0.0))
            rows.append({
                "day": r["day"], "title": r["title"], "sem": label,
                "week": max(0, (r["day"] - start).days // 7),
                "att": att, "cost": cost, "weight": weight,
                "start": _clock(r.get("start_time")),
                "loc": " ".join(str(r.get("location") or "").split()) or None,
            })
        by_sem: dict[str, list[int]] = {}
        for row in rows:
            by_sem.setdefault(row["sem"], []).append(row["week"])
        sems = {s: sorted(w) for s, w in by_sem.items()}
        per_semester = float(median(len(w) for w in sems.values()))
        k = max(1, _round_half_up(per_semester))
        weeks: list[int] = []
        for j in range(k):
            pool = [w[j] for w in sems.values() if len(w) > j]
            weeks.append(_round_half_up(median(pool)) if pool else (weeks[-1] if weeks else 0))

        atts = [r["att"] for r in rows if r["att"] is not None]
        med_att = _round_half_up(median(atts)) if atts else None
        costed = [(r["cost"], r["weight"], r["att"]) for r in rows if r["cost"] is not None]
        fixed, per_head, basis = _cost_model(costed, med_att)
        last = rows[-1]
        share = sum(w for _, w, _ in costed) / len(costed) if costed else 0.0
        titles = list(dict.fromkeys(str(r["title"]).strip() for r in reversed(rows)))[:_MAX_EXAMPLES]
        profiles.append(KindProfile(
            committee_id=int(committee_id), kind=str(kind), occurrences=len(rows), semesters_seen=len(sems),
            per_semester=per_semester, typical_weeks=tuple(weeks),
            typical_weekday=int(_mode([r["day"].weekday() for r in rows], 0)),
            typical_start=_mode([r["start"] for r in rows]),
            typical_location=_mode([r["loc"] for r in rows]),
            median_attendance=med_att, fixed_cost=round(fixed, 2), per_head_cost=round(per_head, 4),
            cost_basis=basis, costed_events=len(costed),
            confidence=_confidence(len(rows), len(costed), share, last["day"], today),
            last_held=last["day"], examples=tuple(titles), last_semester=last["sem"],
        ))
    profiles.sort(key=lambda p: (p.occurrences, p.last_held or date.min), reverse=True)
    return profiles


# --- Recommendations --------------------------------------------------------------

def _days_of(frame: pd.DataFrame | None) -> set[date]:
    if frame is None or frame.empty or "event_date" not in frame.columns:
        return set()
    return {d for d in frame["event_date"].map(_to_date) if d is not None}


def _reason(p: KindProfile, week: int) -> str:
    first = (f"Held {_plural(p.occurrences, 'time')} over {_plural(p.semesters_seen, 'semester')}, "
             f"usually week {week + 1} on {_WEEKDAYS[p.typical_weekday]}")
    clock = _clock_12h(p.typical_start)
    if clock:
        first += f" at {clock}"
    parts = [first]
    if p.median_attendance:
        parts.append(f"about {p.median_attendance} people")
    costed = _plural(p.costed_events, "costed event")
    if p.cost_basis == "per-head fit":
        fixed = f"${p.fixed_cost:,.0f} plus " if p.fixed_cost >= 0.5 else ""
        parts.append(f"{fixed}${p.per_head_cost:,.2f} a head from {costed}")
    elif p.cost_basis == "average" and p.per_head_cost > 0:
        parts.append(f"about ${p.per_head_cost:,.2f} a head from {costed}")
    elif p.cost_basis == "average":
        parts.append(f"about ${p.fixed_cost:,.0f} an event from {costed}")
    else:
        parts.append("no spending data yet")
    text = "; ".join(parts) + "."
    if p.kind in GAME_KINDS and p.examples:
        text += f" Past games: {', '.join(p.examples)}."
    return text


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

    Which kinds are suggested: one held in two or more semesters, or one held in
    the most recent semester of history. A kind held once, in an older semester,
    is left out as a one-off. Weeks are shown 1-based in the reason text.
    """
    if not profiles or window is None:
        return []
    start, end = window
    picked_keys: set[str] = set()
    if planned is not None and not planned.empty and "suggestion_key" in planned.columns:
        picked_keys = {str(k) for k in planned["suggestion_key"].dropna()}
    busy = _days_of(planned)
    club = _days_of(club_events)
    newest = max((p for p in profiles if p.last_held), key=lambda p: p.last_held, default=None)
    latest_sem = newest.last_semester if newest else None

    drafts = []
    for p in profiles:
        if not (p.semesters_seen >= 2 or (latest_sem is not None and p.last_semester == latest_sem)):
            continue
        weeks = p.typical_weeks or (0,)
        for n, week in enumerate(weeks, start=1):
            key = f"{p.committee_id}|{semester}|{p.kind}|{n}"
            if key in dismissed or key in picked_keys:
                continue
            base = start + timedelta(days=7 * int(week))
            base += timedelta(days=(p.typical_weekday - base.weekday()) % 7)
            while base > end:
                base -= timedelta(days=7)
            while base < start:
                base += timedelta(days=7)
            drafts.append((base, p, n, len(weeks), week, key))
    drafts.sort(key=lambda d: (d[0], -d[1].occurrences, d[5]))

    taken = set(busy)
    out: list[Recommendation] = []
    offsets = (0, 1, -1, 2, -2, 3, -3)
    for base, p, n, count, week, key in drafts:
        candidates = [base + timedelta(days=o) for o in offsets if start <= base + timedelta(days=o) <= end]
        day = next((c for c in candidates if c not in taken and c not in club), None) \
            or next((c for c in candidates if c not in taken), base)
        taken.add(day)
        title = p.kind if count == 1 else f"{p.kind} #{n}"
        priority = p.confidence * math.log1p(p.occurrences) * (1 - 0.02 * (n - 1))
        out.append(Recommendation(
            key=key, committee_id=p.committee_id, semester=semester, kind=p.kind, title=title,
            event_date=day, start_time=p.typical_start, location=p.typical_location,
            expected_attendance=p.median_attendance, fixed_cost=p.fixed_cost, per_head_cost=p.per_head_cost,
            reason=_reason(p, week), confidence=p.confidence, priority=round(priority, 4), profile=p,
        ))
    out.sort(key=lambda r: (r.event_date, r.key))
    return out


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
    show them (greyer). No budget set -> everything fits and target is 0
    (and remaining is 0, since there is nothing to measure against).
    """
    planned_cost = float(planned_cost or 0.0)
    if not budget or float(budget) <= 0:
        kept = [replace(r, within_budget=True) for r in recommendations]
        kept.sort(key=lambda r: (r.event_date, r.key))
        return BudgetFit(0.0, share, 0.0, planned_cost, sum(r.estimated_cost for r in kept), 0.0, 0.0, kept)
    budget = float(budget)
    target = budget * share
    used = planned_cost
    fits: set[str] = set()
    for r in sorted(recommendations, key=lambda r: (-r.priority, r.event_date, r.key)):
        cost = r.estimated_cost
        if used + cost <= target + 1e-9:
            fits.add(r.key)
            used += cost
    result = sorted((replace(r, within_budget=r.key in fits) for r in recommendations),
                    key=lambda r: (r.event_date, r.key))
    suggested = used - planned_cost
    return BudgetFit(budget, share, target, planned_cost, suggested, budget - target,
                     target - planned_cost - suggested, result)
