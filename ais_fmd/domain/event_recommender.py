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
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from statistics import median

import pandas as pd

from ..config.vp_committees import budget_ids_for
from ..config.categories import COMMITTEES, RETIRED_LINES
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
    held_semesters: tuple[str, ...] = ()  # every semester it was held in, oldest first
    costed_share: float = 0.0         # costed_events / occurrences: how much of the history has spending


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


# --- What is not an event ----------------------------------------------------------

# Calendar notes and admin items that sit on the club calendar but are not events a
# VP plans or spends on. Matched case-insensitively anywhere in the title. Add new
# patterns here, nowhere else.
NOT_EVENT_PATTERNS: tuple[str, ...] = (
    r"\b(spring|fall|winter|summer|thanksgiving|mod|reading|labor day|memorial day|mlk) ?breaks?\b",
    r"\bholidays?\b",
    r"\b(veterans|labor|memorial|presidents|columbus|juneteenth) day\b",
    r"\bmlk\b",
    r"\boffice hours?\b",
    r"\be-?board\b",                       # eboard / e-board meetings and retreats
    r"\bboard meetings?\b",
    r"\bapps? (open|close|due)\b",
    r"\bmod \d+\b",                        # "Mod 2 Start", "Mod 3 End"
    r"\b(classes|class) (begin|start|end)\b",
    r"\bfinals? (week|begins?)\b",
    r"\breading days?\b",
    r"\bno class(es)?\b",
    r"\bcommencement\b|\bgraduation\b",
)
# Markers that are only noise when nothing was spent on them.
NOT_EVENT_UNLESS_SPEND: tuple[str, ...] = (
    r"\borientation\b",
    r"\bwelcome week\b",
    r"\bwelcome back\b",
)
_NOT_EVENT = re.compile("|".join(NOT_EVENT_PATTERNS), re.I)
_NOT_EVENT_UNLESS_SPEND = re.compile("|".join(NOT_EVENT_UNLESS_SPEND), re.I)
# Other names for committees whose own name isn't how the schedule sheets say it.
_COMMITTEE_ALIASES: dict[int, tuple[str, ...]] = {
    10: ("pd", "prof dev"),
    9: ("mktg",),
    6: ("ops",),
    2: ("treasurer",),
}
_POST_GBM = re.compile(r"\b(post|after)[- ]?\s*gbm\b|\bgbm\s+(social|dinner)\b", re.I)


def _other_committee_pattern(committee_id: int) -> re.Pattern | None:
    own = _own_committee(committee_id)
    names: list[str] = []
    for c in COMMITTEES:
        if c.kind != "committee" or c.id == own:
            continue
        names.append(re.escape(c.name.lower()))
        names.extend(re.escape(a) for a in _COMMITTEE_ALIASES.get(c.id, ()))
    return re.compile(r"\b(" + "|".join(names) + r")\b", re.I) if names else None


def _own_committee(committee_id: int) -> int:
    return RETIRED_LINES[int(committee_id)][0] if int(committee_id) in RETIRED_LINES else int(committee_id)


def _kind_of(title: object) -> str | None:
    text = " ".join(str(title or "").split())
    if _POST_GBM.search(text) and not re.search(r"gbm after hours", text, re.I):
        return "Post-GBM social"
    kind = event_kind(text)[0]
    if not kind:
        return None
    kind = re.sub(r"[\s*!?.,;:]+$", "", kind).strip()
    return kind or None


def _kind_key(kind: str) -> str:
    """Case- and punctuation-insensitive identity of a kind ("Board Meeting*" == "board meeting")."""
    return re.sub(r"[^a-z0-9]+", "", kind.lower())


# --- Helpers ----------------------------------------------------------------------

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MAX_EXAMPLES = 4
_MIN_FIT_EVENTS = 3
_MIN_ATTENDANCE_CV = 0.15
_CONFIDENCE_CAP = 0.95
THIN_COVERAGE = 0.4          # below this share of events with spending, the cost is flagged as thin
_ONE_OFF_PRIORITY = 0.25     # a one-off, when asked for, ranks well below the staples


def _to_date(value: object) -> date | None:
    ts = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(ts) else ts.date()


def _season(day: date) -> str:
    if (day.month, day.day) < (5, 10):
        return "Spring"
    if (day.month, day.day) < (8, 12):
        return "Summer"
    return "Fall"


def _anchor(label: str, fallback: date) -> date:
    """Week 0 of a semester: the usual start of that season ('Spring' = Jan 5), else the term's own start.

    The terms table runs one term straight into the next (Spring starts the day
    after Fall ends), which would call the first January GBM "week 4"; the same
    calendar anchor is used when laying weeks onto the target semester.
    """
    window = guess_window(label)
    return window[0] if window else fallback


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
                return label, _anchor(label, start)
        label = f"{_season(day)} {day.year}"
        return label, _anchor(label, date(day.year, 1, 1))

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


_CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(?:([ap])\.?m\b\.?)?", re.I)


def _parse_clock(text: object) -> tuple[int, bool] | None:
    """
    A start time from a schedule cell -> (minutes after midnight, explicit).

    Takes the first time in the text ("4:30-5:30pm" -> 4:30, borrowing the pm
    from the end of the range). `explicit` is False for a bare hour ("7", "08:45")
    whose AM/PM is a guess, True with an am/pm marker or a 24-hour hour (13-23).
    A bare midnight ("00:00") is an empty cell, not a time.
    """
    raw = " ".join(str(text or "").split())
    if not raw or raw.lower() in {"nan", "none", "nat"}:
        return None
    found = list(_CLOCK.finditer(raw))
    if not found:
        return None
    first = found[0]
    hour, minute = int(first.group(1)), int(first.group(2) or 0)
    marker = (first.group(3) or "").lower()
    if not marker and len(found) > 1:
        marker = next((m.group(3).lower() for m in found[1:] if m.group(3)), "")
    if hour > 23 or minute > 59:
        return None
    if marker:
        if hour > 12:
            return None
        return (hour % 12 + (12 if marker == "p" else 0)) * 60 + minute, True
    if hour == 0 and minute == 0:
        return None
    return hour * 60 + minute, hour >= 13


def _resolve_starts(raw: list[object]) -> list[str | None]:
    """
    "HH:MM" for each raw start-time cell of one kind.

    Bare hours are read as evening: 1-7 -> PM (add 12). 8-11 stay morning unless
    the kind's other, explicit times are clearly evening (median of the explicit
    PM / 24-hour times >= 17:00), then they get +12 too. 12 stays noon.
    """
    parsed = [_parse_clock(r) for r in raw]
    pm = [m for p in parsed if p and p[1] and p[0] >= 12 * 60 for m in [p[0]]]
    evening = bool(pm) and float(median(pm)) >= 17 * 60
    out: list[str | None] = []
    for p in parsed:
        if p is None:
            out.append(None)
            continue
        minutes, explicit = p
        hour = minutes // 60
        if not explicit and (1 <= hour <= 7 or (8 <= hour <= 11 and evening)):
            minutes += 12 * 60
        out.append(f"{minutes // 60:02d}:{minutes % 60:02d}")
    return out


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


def _committee_lines(committee_id: int) -> set[int]:
    """Budget lines whose charges belong to this committee, retired lines (Meeting Food...) included."""
    lines = {int(c) for c in budget_ids_for(committee_id)}
    lines |= {line for line, (target, _) in RETIRED_LINES.items() if target in lines}
    return lines


def _event_costs(events: pd.DataFrame, links: pd.DataFrame, transactions: pd.DataFrame,
                 committee_id: int) -> dict[object, tuple[float, float]]:
    """event_id -> (dollars spent, weight 0-1) from this committee's own budget lines only."""
    if links is None or links.empty or transactions is None or transactions.empty:
        return {}
    lines = _committee_lines(committee_id)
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


def _cost_model(costed: list[tuple[float, float, float | None]], occurrences: int
                ) -> tuple[float, float, str]:
    """
    costed: (cost, weight, attendance or None) of the events that have spending.
    Returns (fixed, per_head, basis).

    "per-head fit": weighted least squares cost = a + b * attendance, a and b >= 0,
    used with >= 3 costed events of known attendance that vary (cv > 0.15) and a
    non-negative slope.

    Otherwise an average over the costed events only (never over events with no
    spending): the weighted mean of cost / that event's own attendance, as
    per_head with fixed 0, so the UI's headcount scales it; if no costed event has
    an attendance, fixed = the weighted mean cost. The basis reads "average" and,
    when fewer than THIN_COVERAGE of the kind's events have spending, "average of
    N costed events" so the page can say how thin the evidence is.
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
    thin = len(costed) < THIN_COVERAGE * occurrences
    basis = f"average of {_plural(len(costed), 'costed event')}" if thin else "average"
    if pts:
        total_w = sum(w for _, w, _ in pts)
        return 0.0, float(sum(w * (c / a) for c, w, a in pts) / total_w), basis
    total_w = sum(max(w, 1e-6) for _, w, _ in costed)
    return float(sum(c * max(w, 1e-6) for c, w, _ in costed) / total_w), 0.0, basis


def _confidence(occurrences: int, costed: int, weight_share: float, last: date, today: date) -> float:
    age = max(0, (today - last).days)
    recency = max(0.0, 1.0 - age / 730)
    coverage = min(1.0, (costed / occurrences) / THIN_COVERAGE) if occurrences else 0.0
    value = (0.40 * min(1.0, occurrences / 6) + 0.25 * min(1.0, costed / 4) * coverage
             + 0.15 * weight_share * coverage + 0.20 * recency)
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
    """
    Profiles of every kind of event `committee_id` has held before `today`, most held first.

    Left out: calendar notes and admin items (NOT_EVENT_PATTERNS), orientation
    markers with no spending, and events whose title names another committee
    ("Marketing Social", "PD Workshop"). Kinds are grouped ignoring case and
    trailing punctuation; two events of one kind on one day count once.
    """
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
    costs = _event_costs(mine, links, transactions, committee_id)
    other = _other_committee_pattern(committee_id)

    def keep(row) -> bool:
        title = str(row["title"] or "")
        if _NOT_EVENT.search(title):
            return False
        if _NOT_EVENT_UNLESS_SPEND.search(title) and row["event_id"] not in costs:
            return False
        if other is not None and (other.match(title.strip()) or other.search(str(row["kind"]))):
            return False
        return True

    mine["kind"] = mine["title"].map(_kind_of)
    mine = mine[mine["kind"].notna()]
    mine = mine[mine.apply(keep, axis=1)] if len(mine) else mine
    if mine.empty:
        return []
    mine["key"] = mine["kind"].map(_kind_key)
    mine = mine[mine["key"] != ""].sort_values(["day", "event_id"], kind="stable")

    lookup = _semester_lookup(terms)
    profiles: list[KindProfile] = []

    for _, group in mine.groupby("key", sort=False):
        records = group.to_dict("records")
        starts = _resolve_starts([r.get("start_time") for r in records])
        # One row per day: a duplicated calendar entry is one event.
        merged: dict[date, dict] = {}
        for r, start_text in zip(records, starts):
            label, anchor = lookup(r["day"])
            att = pd.to_numeric(r.get("attendance"), errors="coerce")
            att = None if pd.isna(att) or att <= 0 else float(att)
            cost, weight = costs.get(r["event_id"], (None, 0.0))
            row = {
                "day": r["day"], "title": r["title"], "kind": r["kind"], "sem": label,
                "week": max(0, (r["day"] - anchor).days // 7), "att": att, "cost": cost, "weight": weight,
                "start": start_text, "loc": " ".join(str(r.get("location") or "").split()) or None,
            }
            old = merged.get(r["day"])
            if old is None:
                merged[r["day"]] = row
                continue
            for field_ in ("att", "start", "loc"):
                old[field_] = old[field_] if old[field_] is not None else row[field_]
            if row["cost"] is not None and (old["cost"] is None or row["cost"] > old["cost"]):
                old["cost"], old["weight"] = row["cost"], row["weight"]
        rows = list(merged.values())
        kind = Counter(r["kind"] for r in rows).most_common(1)[0][0]

        by_sem: dict[str, list[int]] = {}
        for row in rows:
            by_sem.setdefault(row["sem"], []).append(row["week"])
        sems = {s: sorted(w) for s, w in by_sem.items()}
        per_semester = float(median(len(w) for w in sems.values()))
        k = max(1, _round_half_up(per_semester))
        weeks: list[int] = []
        for j in range(k):
            pool = [w[j] for w in sems.values() if len(w) > j]
            week = _round_half_up(median(pool)) if pool else (weeks[-1] if weeks else 0)
            weeks.append(max(week, weeks[-1] + 1) if weeks else week)   # one per week at most

        atts = [r["att"] for r in rows if r["att"] is not None]
        med_att = _round_half_up(median(atts)) if atts else None
        costed = [(r["cost"], r["weight"], r["att"]) for r in rows if r["cost"] is not None]
        fixed, per_head, basis = _cost_model(costed, len(rows))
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
            costed_share=round(len(costed) / len(rows), 3), held_semesters=tuple(sems),
        ))
    profiles.sort(key=lambda p: (p.occurrences, p.last_held or date.min), reverse=True)
    return profiles


# --- Recommendations --------------------------------------------------------------

def _semester_order(label: str) -> tuple[int, int]:
    match = re.match(r"^\s*(fall|spring|summer)\s+(\d{4})", label or "", re.I)
    return (int(match.group(2)), {"spring": 1, "summer": 2, "fall": 3}[match.group(1).lower()]) if match else (0, 0)


def _days_of(frame: pd.DataFrame | None) -> set[date]:
    if frame is None or frame.empty or "event_date" not in frame.columns:
        return set()
    return {d for d in frame["event_date"].map(_to_date) if d is not None}


def _reason(p: KindProfile, week: int) -> str:
    when = f"week {week + 1} on {_WEEKDAYS[p.typical_weekday]}"
    if p.occurrences == 1:
        first = f"Held once, in {p.last_semester or 'an earlier semester'}, in {when}"
    else:
        first = (f"Held {_plural(p.occurrences, 'time')} over {_plural(p.semesters_seen, 'semester')}, "
                 f"usually {when}")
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
    elif p.cost_basis.startswith("average") and p.per_head_cost > 0:
        parts.append(f"about ${p.per_head_cost:,.2f} a head from {costed}")
    elif p.cost_basis.startswith("average"):
        parts.append(f"about ${p.fixed_cost:,.0f} an event from {costed}")
    else:
        parts.append("no spending data yet")
    if p.costed_events and p.occurrences > 1 and p.costed_share < THIN_COVERAGE:
        parts[-1] += f" (only {p.costed_events} of {p.occurrences} have linked spending, so treat it as a floor)"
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
    include_one_offs: bool = False,
    min_confidence: float = 0.0,
) -> list[Recommendation]:
    """
    Lay each profile's usual count onto `semester` (dates inside `window`).

    `planned` (the committee's planned_events for this semester) removes
    recommendations already picked (matching suggestion_key) and avoids
    stacking a suggestion on a day the committee already has something;
    `dismissed` keys are left out; `club_events` (already on the club calendar
    that semester) are avoided as days where possible. Sorted by date.

    Which kinds are suggested: held at least twice, and in two or more semesters
    or in the most recent semester of history. With `include_one_offs`, kinds
    held once in one of the last two semesters come back too, at low priority
    ("Held once, in Fall 2026"). `min_confidence` drops profiles below it.

    Weeks count from the usual start of the season (Spring = Jan 5, Fall = Aug
    15), the same anchor `build_profiles` uses, then are clamped into `window`.
    The reason text shows the week 1-based.
    """
    if not profiles or window is None:
        return []
    start, end = window
    guess = guess_window(semester)
    anchor = guess[0] if guess else start
    picked_keys: set[str] = set()
    if planned is not None and not planned.empty and "suggestion_key" in planned.columns:
        picked_keys = {str(k) for k in planned["suggestion_key"].dropna()}
    busy = _days_of(planned)
    club = _days_of(club_events)
    dated = [p for p in profiles if p.last_held]
    newest = max(dated, key=lambda p: p.last_held, default=None)
    latest_sem = newest.last_semester if newest else None
    last_two = set(sorted({s_ for p in profiles for s_ in (p.held_semesters or (p.last_semester,)) if s_},
                          key=_semester_order, reverse=True)[:2])

    drafts = []
    for p in profiles:
        if p.confidence < min_confidence:
            continue
        one_off = p.occurrences < 2
        if one_off:
            if not (include_one_offs and p.last_semester in last_two):
                continue
        elif not (p.semesters_seen >= 2 or (latest_sem is not None and p.last_semester == latest_sem)):
            continue
        weeks = p.typical_weeks or (0,)
        for n, week in enumerate(weeks, start=1):
            key = f"{p.committee_id}|{semester}|{p.kind}|{n}"
            if key in dismissed or key in picked_keys:
                continue
            base = anchor + timedelta(days=7 * int(week))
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
        if p.occurrences < 2:
            priority *= _ONE_OFF_PRIORITY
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
