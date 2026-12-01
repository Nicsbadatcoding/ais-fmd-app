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
# History counts only from the last two academic years.
RECENT_DAYS = 2 * 365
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
    # --- What a VP is shown about how far to trust the card (council #3, #4) ---
    cost_low: float | None = None     # middle half (25th-75th percentile) of per-event cost; None if nothing costed
    cost_high: float | None = None
    headcount_events: int = 0         # costed events that also have attendance: what a per-head rate rests on
    check_reason: str | None = None   # plain-English warning when the estimate is suspect, else None
    happens_level: str = "rare"       # "reliable" | "occasional" | "rare"
    cost_level: str = "none"          # "solid" | "rough" | "none"
    when_text: str = ""               # "usually Wednesdays around 6:30 PM, about 8 a semester"
    when_text_any_day: str = ""       # the same without the weekday, for a date moved off it
    seasons: tuple[str, ...] = ()     # "Spring" / "Summer" / "Fall": the seasons it has been held in
    # The past events behind the card, newest first, at most MAX_EVIDENCE:
    # (date, title, attendance or None, linked dollars or None, confirmed dollars or None)
    evidence_rows: tuple = ()
    # Never had any spending, by event link or by its own budget line (a Basketball game): a free outing,
    # left out of suggestions unless asked for.
    free_event: bool = False
    # "from Meeting Food spending: about $310 per GBM over 4 semesters" when the cost came from the kind's own line.
    line_basis: str | None = None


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
    reason: str                       # plain English, e.g. "Held 6 times over 4 semesters. About 45 people. ..."
    confidence: float
    priority: float                   # higher = keep first when the budget is tight
    within_budget: bool = True        # set by fit_to_budget
    profile: KindProfile | None = None
    when_text: str = ""               # plain "when", true of this date (no weekday the date is not on)
    excluded_from_total: bool = False  # cost unknown or suspect: shown, but not counted in the budget total
    date_tba: bool = False            # a game whose date is not announced: event_date is a placeholder

    @property
    def estimated_cost(self) -> float:
        return estimate_cost(self.fixed_cost, self.per_head_cost, self.expected_attendance)

    @property
    def happens_level(self) -> str | None:
        return self.profile.happens_level if self.profile else None

    @property
    def cost_level(self) -> str | None:
        return self.profile.cost_level if self.profile else None

    @property
    def check_reason(self) -> str | None:
        return self.profile.check_reason if self.profile else None

    @property
    def cost_low(self) -> float | None:
        return self.profile.cost_low if self.profile else None

    @property
    def cost_high(self) -> float | None:
        return self.profile.cost_high if self.profile else None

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
            "note": (("Date to be announced. " if self.date_tba else "") + self.reason)[:200],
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
    not_counted: int = 0              # recommendations left out of `suggested` (cost unknown or suspect)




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
_RARE_PRIORITY = 0.5         # "rare" kinds rank below the ones that reliably happen
_CHECK_PRIORITY = 0.7        # a card with a "check this" warning ranks below one without


def _excluded(profile: KindProfile | None) -> bool:
    """Cost unknown, or flagged as suspect: shown on the plan, but left out of the suggested total."""
    return bool(profile and (profile.cost_level == "none" or profile.check_reason))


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


_EMPTY_TEXT = {"", "nan", "none", "null", "nat", "n/a", "na"}
MAX_EVIDENCE = 12
_SEASON_ORDER = ("Spring", "Summer", "Fall")
_WEEKDAYS_PLURAL = tuple(w + "s" for w in _WEEKDAYS)
_TIME_AGREE_SHARE = 0.6        # share of dated past events whose start must agree to quote a time
_TIME_AGREE_MINUTES = 60
_EARLIEST_QUOTED_START = 9 * 60   # an "8:00 AM" club event is a parsing guess, not something to print
# check_reason thresholds (council #3)
_PER_HEAD_HIGH, _PER_HEAD_LOW = 2.5, 0.4
_DOMINANT_CHARGE = 0.6


def _clean_text(value: object) -> str | None:
    """A cell as plain text, or None for blanks and the strings pandas/None leave behind ("nan")."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = " ".join(str(value).split())
    return None if text.lower() in _EMPTY_TEXT else text


def _percentile(values: list[float], q: float) -> float:
    """Linear-interpolated percentile (q in 0-1) of a non-empty list."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _money(value: float) -> str:
    return f"${value:,.0f}"


def _kinds(kind: str, count: int) -> str:
    """"GBM" -> "GBMs" (for 2 or more) / "GBM"; kinds already ending in s stay as they are."""
    return kind if count == 1 or kind.lower().endswith("s") else kind + "s"


def _season_of_label(label: str | None, day: date) -> str:
    word = (label or "").split(" ")[0].capitalize()
    return word if word in _SEASON_ORDER else _season(day)


def _season_of_semester(semester: str) -> str | None:
    word = (semester or "").strip().split(" ")[0].capitalize()
    return word if word in _SEASON_ORDER else None


def _part_of_month(day: date) -> str:
    return "early" if day.day <= 10 else ("mid" if day.day <= 20 else "late")


def _quoted_time(starts: list[str | None], total: int) -> str | None:
    """
    "6:30 PM" when at least 60% of the kind's dated past events started within an
    hour of each other, else None (a time a minority used is not "usually").
    """
    minutes = []
    for text in starts:
        if text:
            try:
                h, m = text.split(":")
                minutes.append(int(h) * 60 + int(m))
            except ValueError:
                continue
    if not minutes or total <= 0:
        return None
    best: list[int] = []
    for anchor in minutes:
        group = [m for m in minutes if abs(m - anchor) <= _TIME_AGREE_MINUTES]
        if len(group) > len(best):
            best = group
    if len(best) / total < _TIME_AGREE_SHARE:
        return None
    centre = int(round(float(median(best)) / 5.0) * 5)
    if centre < _EARLIEST_QUOTED_START:
        return None
    return _clock_12h(f"{centre // 60:02d}:{centre % 60:02d}")


def _when_texts(days: list[date], starts: list[str | None], per_semester: float,
                semesters_seen: int, weekday: int) -> tuple[str, str]:
    """
    (with weekday, without weekday) plain "when" phrases. Never a week of the term.

      usually Wednesdays around 6:30 PM, about 8 a semester
      once a semester, usually early February
      usually a Saturday in mid-October            (a single past event)
    The weekday is named only when at least half the past events fell on it.
    """
    n = len(days)
    if n == 0:
        return "", ""
    clock = _quoted_time(starts, n)
    around = f" around {clock}" if clock else ""
    day_share = sum(1 for d in days if d.weekday() == weekday) / n
    names_day = day_share >= 0.5
    count = max(1, _round_half_up(per_semester))
    ordinals = sorted(d.timetuple().tm_yday for d in days)
    mid = date(2001, 1, 1) + timedelta(days=int(median(ordinals)) - 1)
    part = _part_of_month(mid)
    when_month = f"{part}{'-' if part == 'mid' else ' '}{mid.strftime('%B')}"

    def build(with_day: bool) -> str:
        if count >= 2:
            lead = f"usually {_WEEKDAYS_PLURAL[weekday]}{around}" if with_day and names_day else                 (f"usually{around}" if clock else "")
            tail = f"about {count} a semester"
            return f"{lead}, {tail}" if lead else tail
        if semesters_seen >= 2:
            if len({_season(d) for d in days}) > 1:      # Fall and Spring dates would average into May
                return f"once a semester{', usually' + around if around else ''}"
            return f"once a semester, usually {when_month}{around}"
        article = f"a {_WEEKDAYS[weekday]} in " if with_day and names_day else "in "
        return f"usually {article}{when_month}{around}"

    return build(True), build(False)


def _happens_level(occurrences: int, semesters_seen: int) -> str:
    if occurrences >= 5 and semesters_seen >= 3:
        return "reliable"
    return "occasional" if occurrences >= 2 else "rare"


def _per_head_rate(fixed: float, per_head: float, attendance: int | None) -> float | None:
    """Dollars a person at a typical event of this kind, or None when it can't be said."""
    if not attendance or attendance <= 0 or (fixed <= 0 and per_head <= 0):
        return None
    return estimate_cost(fixed, per_head, attendance) / attendance


def _owned_by(frame: pd.DataFrame, committee_id: int) -> pd.Series:
    """Which charges are this committee's: by purpose ruling first, then line (event_ownership)."""
    from .event_ownership import charge_committee

    purposes = frame["purpose"] if "purpose" in frame.columns else pd.Series(None, index=frame.index)
    return pd.Series(
        [charge_committee(c, p) == committee_id for c, p in zip(frame["budget_category"], purposes)],
        index=frame.index,
    )


def _committee_lines(committee_id: int) -> set[int]:
    """Budget lines whose charges belong to this committee, retired lines (Meeting Food...) included."""
    lines = {int(c) for c in budget_ids_for(committee_id)}
    lines |= {line for line, (target, _) in RETIRED_LINES.items() if target in lines}
    return lines


def _event_cost_detail(events: pd.DataFrame, links: pd.DataFrame, transactions: pd.DataFrame,
                       committee_id: int) -> dict[object, tuple[float, float, float, float]]:
    """
    event_id -> (dollars spent, weight 0-1, largest single charge, dollars from confirmed links),
    from this committee's own budget lines only.
    """
    if links is None or links.empty or transactions is None or transactions.empty:
        return {}
    lines = _committee_lines(committee_id)
    keep = [c for c in ("transactionid", "amount", "budget_category", "purpose") if c in transactions.columns]
    spend = transactions[keep].copy()
    spend["amount"] = pd.to_numeric(spend["amount"], errors="coerce")
    spend = spend[(spend["amount"] < 0) & _owned_by(spend, committee_id)]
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
    joined["confirmed_out"] = joined["out"].where(confirmed, 0.0)
    result: dict[object, tuple[float, float, float, float]] = {}
    for event_id, group in joined.groupby("event_id", sort=False):
        total = float(group["out"].sum())
        if total <= 0:
            continue
        result[event_id] = (total, float((group["out"] * group["w"]).sum() / total),
                            float(group["out"].max()), float(group["confirmed_out"].sum()))
    return result


# Kinds with a budget line / purpose of their own, which records their spending far better than event links do.
# kind key -> (purposes, season the line applies to or None, name shown to a VP)
LINE_KINDS: dict[str, tuple[tuple[str, ...], str | None, str]] = {
    "gbm": (("Meeting Food", "GBM Catering"), None, "Meeting Food"),
    "formal": (("Formal",), "Spring", "Formal"),
    "semiformal": (("Formal",), "Fall", "Formal"),
    "passportouting": (("ISOM Passport",), None, "ISOM Passport"),
    "roadtrip": (("Road Trip",), None, "Road Trip"),
    "roadtrips": (("Road Trip",), None, "Road Trip"),
    # Consulting pays members' gas and lunch to reach the client presentations
    # (midpoint and final), reimbursed by Zelle weeks later and rarely linked to
    # the event (2026-12-01). Booked as Travel Reimbursement or Reimbursement.
    "consultingfinalpresentations": (("Travel Reimbursement", "Reimbursement"), None, "travel reimbursement"),
}


def _line_spend(transactions: pd.DataFrame, committee_id: int, lookup) -> dict[str, dict[str, float]]:
    """purpose (lower case) -> {semester: dollars out}, this committee's own budget lines only."""
    if transactions is None or transactions.empty or "purpose" not in transactions.columns:
        return {}
    spend = transactions[["transaction_date", "amount", "budget_category", "purpose"]].copy()
    spend["amount"] = pd.to_numeric(spend["amount"], errors="coerce")
    spend = spend[(spend["amount"] < 0) & _owned_by(spend, committee_id)]
    out: dict[str, dict[str, float]] = {}
    for when, amount, purpose in zip(spend["transaction_date"], spend["amount"], spend["purpose"]):
        day = _to_date(when)
        if day is None or not isinstance(purpose, str):
            continue
        sem = lookup(day)[0]
        bucket = out.setdefault(purpose.strip().lower(), {})
        bucket[sem] = bucket.get(sem, 0.0) - float(amount)
    return out


def _line_samples(key: str, rows: list[dict], spend: dict[str, dict[str, float]]
                  ) -> tuple[list[tuple[float, float, float | None]], int, str] | None:
    """
    (per-semester cost samples, events in those semesters, line name) for a kind with its own line.

    One sample per semester the kind was held in and the line was spent from:
    that semester's outflow on the purpose / the kind's events that semester.
    """
    config = LINE_KINDS.get(key)
    if config is None:
        return None
    purposes, season, label = config
    totals: dict[str, float] = {}
    for purpose in purposes:
        for sem, amount in spend.get(purpose.lower(), {}).items():
            totals[sem] = totals.get(sem, 0.0) + amount
    samples: list[tuple[float, float, float | None]] = []
    events = 0
    by_sem: dict[str, list[dict]] = {}
    for r in rows:
        by_sem.setdefault(r["sem"], []).append(r)
    for sem, group in by_sem.items():
        if season and _season_of_semester(sem) != season:
            continue
        total = totals.get(sem, 0.0)
        if total <= 0:
            continue
        atts = [g["att"] for g in group if g["att"] is not None]
        samples.append((total / len(group), 1.0, float(sum(atts) / len(atts)) if atts else None))
        events += len(group)
    return (samples, events, label) if samples else None


def _event_costs(events: pd.DataFrame, links: pd.DataFrame, transactions: pd.DataFrame,
                 committee_id: int) -> dict[object, tuple[float, float]]:
    """event_id -> (dollars spent, weight 0-1) from this committee's own budget lines only."""
    return {k: (v[0], v[1]) for k, v in _event_cost_detail(events, links, transactions, committee_id).items()}


def _cost_model(costed: list[tuple[float, float, float | None]], occurrences: int
                ) -> tuple[float, float, str]:
    """
    costed: (cost, weight, attendance or None) of the events that have spending.
    Returns (fixed, per_head, basis).

    "per-head fit": weighted least squares cost = a + b * attendance, a and b >= 0,
    used with >= 3 costed events of known attendance that vary (cv > 0.15) and a
    non-negative slope.

    Otherwise an average over the costed events only (never over events with no
    spending), and how far a per-head rate can be trusted depends on
    `headcount_events` = costed events that also have an attendance:

      * 3 or more: the weighted mean of cost / that event's own attendance, as
        per_head with fixed 0, so the UI's headcount scales it. Basis "average".
      * exactly 2: the same, but the basis says so: "average, rough per-head
        (only 2 headcounts)".
      * 0 or 1: a per-head rate would rest on nothing, so none is made up:
        fixed = the median event cost and per_head = 0. Basis "average".

    When fewer than THIN_COVERAGE of the kind's events have spending, the basis
    reads "average of N events with spending" so the page can say how thin the
    evidence is.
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
    basis = f"average of {_plural(len(costed), 'event')} with spending" if thin else "average"
    if len(pts) >= 2:
        if len(pts) < _MIN_FIT_EVENTS and not thin:
            basis = f"average, rough per-head (only {len(pts)} headcounts)"
        total_w = sum(w for _, w, _ in pts)
        return 0.0, float(sum(w * (c / a) for c, w, a in pts) / total_w), basis
    return float(median(c for c, _, _ in costed)), 0.0, basis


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
    # Recent years only (2026-12-01): how the club runs events now, not in 2022.
    recent = pd.to_datetime(events["event_date"], errors="coerce").dt.date >= today - timedelta(days=RECENT_DAYS)
    events = events[recent]
    mine = events[pd.to_numeric(events["committee_id"], errors="coerce") == int(committee_id)].copy()
    if mine.empty:
        return []
    mine["day"] = mine["event_date"].map(_to_date)
    mine = mine[mine["day"].notna()]
    mine = mine[mine["day"].map(lambda d: d < today)]
    if mine.empty:
        return []
    detail = _event_cost_detail(mine, links, transactions, committee_id)
    costs = {k: (v[0], v[1]) for k, v in detail.items()}
    other = _other_committee_pattern(committee_id)

    def keep(row) -> bool:
        title = str(row["title"] or "")
        if _NOT_EVENT.search(title):
            return False
        if _NOT_EVENT_UNLESS_SPEND.search(title) and row["event_id"] not in costs:
            return False
        if _kind_key(str(row["kind"])) == "gbm":      # a GBM is its committee's, whatever its speaker's title says
            return True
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
    line_spend = _line_spend(transactions, committee_id, lookup)
    drafts: list[dict] = []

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
            _, _, biggest, confirmed = detail.get(r["event_id"], (0.0, 0.0, 0.0, 0.0))
            row = {
                "day": r["day"], "title": r["title"], "kind": r["kind"], "sem": label,
                "week": max(0, (r["day"] - anchor).days // 7), "att": att, "cost": cost, "weight": weight,
                "biggest": biggest, "confirmed": confirmed,
                "start": start_text, "loc": _clean_text(r.get("location")),
            }
            old = merged.get(r["day"])
            if old is None:
                merged[r["day"]] = row
                continue
            for field_ in ("att", "start", "loc"):
                old[field_] = old[field_] if old[field_] is not None else row[field_]
            if row["cost"] is not None and (old["cost"] is None or row["cost"] > old["cost"]):
                for field_ in ("cost", "weight", "biggest", "confirmed"):
                    old[field_] = row[field_]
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
        line = _line_samples(str(group["key"].iloc[0]), rows, line_spend)
        link_sems = len({r["sem"] for r in rows if r["cost"] is not None})
        use_line = line is not None and len(line[0]) > link_sems
        if use_line:
            costed, covered, line_label = line
            fixed, per_head, basis = _cost_model(costed, len(costed))
            line_basis = (f"from {line_label} spending: about {_money(median(c for c, _, _ in costed))} "
                          f"per {kind} over {_plural(len(costed), 'semester')}")
        else:
            covered, line_basis = None, None
            fixed, per_head, basis = _cost_model(costed, len(rows))
        free = not costed and line is None
        last = rows[-1]
        share = sum(w for _, w, _ in costed) / len(costed) if costed else 0.0
        titles = list(dict.fromkeys(str(r["title"]).strip() for r in reversed(rows)))[:_MAX_EXAMPLES]
        weekday = int(_mode([r["day"].weekday() for r in rows], 0))
        days = [r["day"] for r in rows]
        when, when_any = _when_texts(days, [r["start"] for r in rows], per_semester, len(sems), weekday)
        costs_list = [c for c, _, _ in costed]
        if not costs_list:
            low = high = None
        elif len(costs_list) < 3:
            low, high = min(costs_list), max(costs_list)
        else:
            low, high = _percentile(costs_list, 0.25), _percentile(costs_list, 0.75)
        total_spend = sum(costs_list)
        biggest = max((r["biggest"] for r in rows if r["cost"] is not None), default=0.0)
        if use_line:
            check = None
        elif len(costed) == 1:
            check = (f"Based on one payment of {_money(costs_list[0])} "
                     f"that may cover more than this event.")
        elif len(costed) >= 3 and total_spend > 0 and biggest / total_spend > _DOMINANT_CHARGE:
            check = (f"One payment of {_money(biggest)} is most of what this adds up to, "
                     f"so it may cover more than one event.")
        else:
            check = None
        evidence = tuple(
            (r["day"], str(r["title"]).strip(), None if r["att"] is None else int(round(r["att"])),
             r["cost"], (r["confirmed"] if r["cost"] is not None else None))
            for r in sorted(rows, key=lambda r: r["day"], reverse=True)[:MAX_EVIDENCE]
        )
        seasons = tuple(sorted({_season_of_label(r["sem"], r["day"]) for r in rows}, key=_SEASON_ORDER.index))
        drafts.append(dict(
            committee_id=int(committee_id), kind=str(kind), occurrences=len(rows), semesters_seen=len(sems),
            per_semester=per_semester, typical_weeks=tuple(weeks), typical_weekday=weekday,
            typical_start=_mode([r["start"] for r in rows]),
            typical_location=_mode([r["loc"] for r in rows]),
            median_attendance=med_att, fixed_cost=round(fixed, 2), per_head_cost=round(per_head, 4),
            cost_basis=basis, costed_events=covered if use_line else len(costed),
            confidence=_confidence(len(rows), covered if use_line else len(costed), share, last["day"], today),
            last_held=last["day"], examples=tuple(titles), last_semester=last["sem"],
            costed_share=round((covered if use_line else len(costed)) / len(rows), 3), held_semesters=tuple(sems),
            cost_low=None if low is None else round(low, 2), cost_high=None if high is None else round(high, 2),
            headcount_events=sum(1 for _, _, a in costed if a is not None and a > 0),
            check_reason=check, happens_level=_happens_level(len(rows), len(sems)),
            when_text=when, when_text_any_day=when_any, seasons=seasons, evidence_rows=evidence,
            free_event=free, line_basis=line_basis,
        ))

    # Per-head cost far from the committee's own norm is suspect (needs a few kinds to define "norm").
    rates = {i: _per_head_rate(d["fixed_cost"], d["per_head_cost"], d["median_attendance"])
             for i, d in enumerate(drafts)}
    known = [r for r in rates.values() if r]
    norm = float(median(known)) if len(known) >= 3 else None
    profiles: list[KindProfile] = []
    for i, d in enumerate(drafts):
        rate = rates[i]
        if d["check_reason"] is None and norm and rate:
            if rate > _PER_HEAD_HIGH * norm or rate < _PER_HEAD_LOW * norm:
                d["check_reason"] = (f"Works out to about ${rate:,.2f} a person, far from the usual "
                                     f"${norm:,.2f} for this committee's events.")
        if d["costed_events"] == 0:
            d["cost_level"] = "none"
        elif d["costed_events"] >= 4 and d["costed_share"] >= THIN_COVERAGE and d["check_reason"] is None:
            d["cost_level"] = "solid"
        else:
            d["cost_level"] = "rough"
        profiles.append(KindProfile(**d))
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


def _reason(p: KindProfile) -> str:
    """Plain-language "why this card": how often, how many people, what it cost. No jargon, no weeks."""
    if p.occurrences == 1:
        parts = [f"Held once, in {p.last_semester or 'an earlier semester'}."]
    else:
        parts = [f"Held {_plural(p.occurrences, 'time')} over {_plural(p.semesters_seen, 'semester')}."]
    if p.median_attendance:
        parts.append(f"About {p.median_attendance} people.")
    n, h = p.costed_events, p.headcount_events
    past = f"{n} past {_kinds(p.kind, n)}"
    if p.line_basis:
        parts.append(f"Cost {p.line_basis}.")
    elif p.free_event:
        parts.append("No spending was ever recorded for this, so it looks like a free outing.")
    elif n == 0 or p.cost_basis == "no spending data":
        parts.append(f"No spending is linked to past {_kinds(p.kind, 2)} yet, so there is no cost estimate.")
    else:
        headcount = ("all had a headcount" if h == n else
                     "none had a headcount" if h == 0 else f"{h} had a headcount")
        if n <= 2:
            typical = estimate_cost(p.fixed_cost, p.per_head_cost, p.median_attendance)
            parts.append(f"Cost from {past} ({headcount}): a rough guess of about {_money(typical)}.")
        elif p.cost_low is not None and p.cost_high is not None:
            parts.append(f"Cost from {past} ({headcount}): usually "
                         f"{_money(p.cost_low)}\u2013{_money(p.cost_high)}.")
        if p.per_head_cost > 0 and h < 3:
            parts.append(f"Only {_plural(h, 'event')} had a headcount, so the per-person rate is rough.")
        if p.occurrences > 1 and p.costed_share < THIN_COVERAGE:
            parts.append(f"Only {n} of {p.occurrences} {'has' if n == 1 else 'have'} linked spending, "
                         f"so it may be low.")
    text = " ".join(parts)
    if p.kind in GAME_KINDS and p.examples:
        text += f" Past games: {', '.join(p.examples)}."
    return text


# Opponents a VP expects to see first when only some of a kind's games get an event.
RIVALS = ("florida state", "fsu", "georgia", "lsu", "tennessee", "kentucky", "south carolina", "alabama", "miami",
          "texas", "ole miss", "mississippi", "missouri", "oklahoma", "auburn", "arkansas", "vanderbilt",
          "texas a&m", "clemson", "ohio state", "florida st")
_GAME_VENUES = {"Tailgate": ("home",), "Watch party": ("away", "neutral"), "Away game": ("neutral",)}


def _game_list(games: list[dict] | None, window: tuple[date, date]) -> list[dict]:
    """Games as {day (date | None = TBA), opponent, venue}; dated ones outside the window are dropped."""
    out: dict[str, dict] = {}
    for g in games or []:
        opponent = _clean_text(g.get("opponent"))
        venue = str(g.get("venue") or "").strip().lower()
        if not opponent or venue not in ("home", "away", "neutral"):
            continue
        raw = g.get("date", g.get("game_date"))
        day = _to_date(raw) if not (raw is None or (isinstance(raw, float) and pd.isna(raw))) else None
        if day is not None and not (window[0] <= day <= window[1]):
            continue
        out.setdefault(opponent.lower(), {"day": day, "opponent": opponent, "venue": venue})
    return list(out.values())


def _last_saturday(window: tuple[date, date]) -> date:
    end = window[1]
    return end - timedelta(days=(end.weekday() - 5) % 7)


def _game_recommendations(profiles: list[KindProfile], semester: str, window: tuple[date, date], games: list[dict],
                          *, picked: set[str], dismissed, min_confidence: float, include_free: bool
                          ) -> list[Recommendation]:
    """Tailgates on home games, watch parties on away games: one suggestion per game, never from history."""
    out: list[Recommendation] = []
    for p in profiles:
        venues = _GAME_VENUES.get(p.kind)
        if venues is None or p.confidence < min_confidence or (p.free_event and not include_free):
            continue
        mine = [g for g in games if g["venue"] in venues]
        mine.sort(key=lambda g: (g["opponent"].lower().replace(".", "") not in RIVALS, g["day"] is None,
                                 g["day"] or date.max, g["opponent"]))
        usual = max(1, _round_half_up(p.per_semester))
        for rank, g in enumerate(mine):
            slug = re.sub(r"[^a-z0-9]+", "-", g["opponent"].lower()).strip("-")
            key = f"{p.committee_id}|{semester}|{p.kind}|{slug}"
            if key in dismissed or key in picked:
                continue
            tba = g["day"] is None
            day = _last_saturday(window) if tba else g["day"]
            word = "at" if g["venue"] == "away" else "vs"
            when_game = "date to be announced" if tba else _fmt_day(day)
            site = {"home": "Home game", "away": "Away game", "neutral": "Neutral-site game"}[g["venue"]]
            priority = p.confidence * math.log1p(p.occurrences)
            if rank >= usual:
                priority *= 0.4            # past the usual number a semester: kept, but the budget drops it first
            if p.occurrences < 2:
                priority *= _ONE_OFF_PRIORITY
            if p.happens_level == "rare":
                priority *= _RARE_PRIORITY
            if p.check_reason:
                priority *= _CHECK_PRIORITY
            out.append(Recommendation(
                key=key, committee_id=p.committee_id, semester=semester, kind=p.kind,
                title=f"{p.kind} \u00b7 {word} {g['opponent']}", event_date=day, start_time=p.typical_start,
                location=_clean_text(p.typical_location), expected_attendance=p.median_attendance,
                fixed_cost=p.fixed_cost, per_head_cost=p.per_head_cost,
                reason=f"{site} {word} {g['opponent']}, {when_game}. " + _reason(p),
                confidence=p.confidence, priority=round(priority, 4), profile=p,
                when_text="date to be announced" if tba else "on game day",
                excluded_from_total=_excluded(p), date_tba=tba,
            ))
    return out


def _fmt_day(day: date) -> str:
    return f"{day:%a %b} {day.day}"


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
    any_season: bool = False,
    games: list[dict] | None = None,
    include_free: bool = False,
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

    A kind is only suggested for a semester whose season (Fall/Spring/Summer) it
    has been held in before (a Halloween party is not suggested in Spring);
    `any_season=True` switches that off.

    Tailgate, Watch party and Away game are never laid out from history: they
    follow `games` ({date | None, opponent, venue}): a tailgate on each home
    game, a watch party on each away or neutral-site game (an Away game on each
    neutral-site one), dated the game day, or flagged `date_tba` with the
    window's last Saturday as a placeholder. No `games` -> none of those kinds.
    Free outings (`profile.free_event`) are left out unless `include_free`.

    Weeks count from the usual start of the season (Spring = Jan 5, Fall = Aug
    15), the same anchor `build_profiles` uses, then are clamped into `window`.
    A day that clashes moves by whole weeks first (the same weekday, up to two
    weeks either way, inside the window); only when none of those is free does
    it move 1-3 days, and then its `when_text` no longer names a weekday.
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

    target_season = None if any_season else _season_of_semester(semester)
    drafts = []
    for p in profiles:
        if p.confidence < min_confidence or p.kind in GAME_KINDS:
            continue
        if p.free_event and not include_free:
            continue
        if target_season and p.seasons and target_season not in p.seasons:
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
    week_moves = (0, 7, -7, 14, -14)
    day_moves = (1, -1, 2, -2, 3, -3)
    for base, p, n, count, week, key in drafts:
        same_weekday = [base + timedelta(days=o) for o in week_moves
                        if start <= base + timedelta(days=o) <= end]
        shifted = [base + timedelta(days=o) for o in day_moves
                   if start <= base + timedelta(days=o) <= end]
        day = next((c for c in same_weekday if c not in taken and c not in club), None) \
            or next((c for c in shifted if c not in taken and c not in club), None) \
            or next((c for c in same_weekday if c not in taken), None) \
            or next((c for c in shifted if c not in taken), base)
        taken.add(day)
        title = p.kind if count == 1 else f"{p.kind} #{n}"
        priority = p.confidence * math.log1p(p.occurrences) * (1 - 0.02 * (n - 1))
        if p.occurrences < 2:
            priority *= _ONE_OFF_PRIORITY
        if p.happens_level == "rare":
            priority *= _RARE_PRIORITY
        if p.check_reason:
            priority *= _CHECK_PRIORITY
        when = p.when_text if day.weekday() == p.typical_weekday else (p.when_text_any_day or "")
        out.append(Recommendation(
            key=key, committee_id=p.committee_id, semester=semester, kind=p.kind, title=title,
            event_date=day, start_time=p.typical_start, location=_clean_text(p.typical_location),
            expected_attendance=p.median_attendance, fixed_cost=p.fixed_cost, per_head_cost=p.per_head_cost,
            reason=_reason(p), confidence=p.confidence, priority=round(priority, 4), profile=p,
            when_text=when, excluded_from_total=_excluded(p),
        ))
    out.extend(_game_recommendations(
        profiles, semester, window, _game_list(games, window), picked=picked_keys, dismissed=dismissed,
        min_confidence=min_confidence, include_free=include_free))
    out.sort(key=lambda r: (r.event_date, r.date_tba, r.key))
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

    Recommendations whose cost is not known or looks wrong (`excluded_from_total`)
    are returned with within_budget True but never counted in `suggested` or
    against the target; `not_counted` says how many there were.
    """
    planned_cost = float(planned_cost or 0.0)
    recommendations = [r if r.excluded_from_total or not _excluded(r.profile)
                       else replace(r, excluded_from_total=True) for r in recommendations]
    counted = [r for r in recommendations if not r.excluded_from_total]
    left_out = len(recommendations) - len(counted)
    if not budget or float(budget) <= 0:
        kept = [replace(r, within_budget=True) for r in recommendations]
        kept.sort(key=lambda r: (r.event_date, r.key))
        return BudgetFit(0.0, share, 0.0, planned_cost, sum(r.estimated_cost for r in counted), 0.0, 0.0, kept,
                         not_counted=left_out)
    budget = float(budget)
    target = budget * share
    used = planned_cost
    fits: set[str] = set()
    for r in sorted(counted, key=lambda r: (-r.priority, r.event_date, r.key)):
        cost = r.estimated_cost
        if used + cost <= target + 1e-9:
            fits.add(r.key)
            used += cost
    result = sorted((replace(r, within_budget=r.excluded_from_total or r.key in fits) for r in recommendations),
                    key=lambda r: (r.event_date, r.key))
    suggested = used - planned_cost
    return BudgetFit(budget, share, target, planned_cost, suggested, budget - target,
                     target - planned_cost - suggested, result, not_counted=left_out)
