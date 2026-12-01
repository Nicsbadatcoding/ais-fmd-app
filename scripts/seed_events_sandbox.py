"""
Seed the SANDBOX database with the club's event history and an inferred
charge-to-event link for each historic purchase the rules can place.

    python scripts/seed_events_sandbox.py [--db PATH] [--sources sandbox_data/sources]
    python scripts/seed_events_sandbox.py --build-headcounts <folder of form CSVs> [--sources ...]

Why (2026-11-27): the event planner averages what past events cost, and it can
only do that if past charges are tied to past events. Nobody linked them by
hand, so this does a first pass with the rules in `domain/events.py` and marks
every link 'inferred' so a person can confirm or correct it later. Nothing here
touches live Supabase; it reads local files and writes the local SQLite sandbox
(run `scripts/mirror_supabase.py` first so the charge ledger is there).

What it does, in order (re-running adds nothing new):

 0) FOLD. The mirror is pre-migration-017, so Formal, Passport, Meeting Food and
    other retired lines are still separate committees. `fold_retired_lines`
    applies 017's transformation to the SANDBOX file only (never Supabase) so the
    Membership VP's scope (committee 5) sees those charges: category moved to
    the receiving committee, old line's name kept as the purpose, term budgets
    added into the receiving committee, retired committee rows deleted. Also
    runnable alone as --fold-retired-lines; skip it with --skip-fold.

 a) EVENTS. Reads the Membership "AIS Event Schedule" workbooks in
    <sources>/schedules/ with `parse_schedule_workbook` and stores them
    (actor "seed: event schedules"). Three adjustments for old workbooks:
      - the 2024-2025 workbook's date column is headed "Week" and its time
        column "Time"; both are renamed in memory to the names the parser
        reads, so that file yields events;
      - a workbook only supplies the two semesters of its own school year
        (Fall 2024 + Spring 2025 for "2024-2025"); the stray "Fall 2025" sheet
        in that file is an early draft and the 2025-2026 workbooks win;
      - two workbooks listing the same day with one title being the start of
        the other ("GBM 8" and "GBM 8- 4 corners") count once, keeping the
        longer title. Membership's workbooks are read before the all-club ones.
    A workbook with no dates (the 2023-2024 summary: event, headcount,
    description) yields no events and is reported, not guessed at.

 b) HEADCOUNTS. Applies <sources>/form_headcounts.json (counts only, built from
    sign-in/RSVP Google Form responses by --build-headcounts; no names, emails
    or answers are ever written). A count fills an event that has no attendance
    yet. It also replaces the schedule's number when the entry is a "signin"
    (a deduplicated check-in list is a measured count; the schedule column is a
    VP's estimate). RSVP and ticket forms never override a schedule number:
    people RSVP and don't come.

 c) LINKS. Runs `suggest_links` over every historic outflow and stores matches
    as status 'inferred' with `record_inferred_links` (actor "seed: inferred
    links"); a charge that already has any link, confirmed or inferred, keeps
    it. Choices made here:
      - ledger buckets (Dues, Transfers, Sponsorship/Donation, Refunded) and
        Treasury/Overhead are not event spending and are never linked;
      - a retired budget line (Meeting Food, Formal, Passport, Road Trip...) is
        scored as the committee it folds into today (config.categories
        .current_committee_id), in memory only: stored categories are never
        changed;
      - the rules' own "Low" confidence (two events nearly tied) is dropped;
      - a match must rest on more than the date: the merchant, its kind, or
        the committee must also agree (a charge that merely falls on an event's
        day is not evidence). MIN_SCORE and this rule were set from a hand
        spot-check, see MIN_SCORE below;
      - stored confidence = score / 2, capped at 1.0, 2 decimals (the rules'
        best realistic score is about 2.25; 1.0 means "as sure as rules get").

 c2) TIER 2. Charges still unlinked on Membership/Consulting lines get a lower
    confidence "Likely: ..." proposal (0.35 to 0.5) when the event is on the same
    committee, the spend was the day of or up to 3 days before it (a
    reimbursement up to 14 days after), the merchant's kind fits the event's
    kind, and no other event ties it. See the tier-2 comment block for the exact
    rule and confidence mapping. Tier 1 runs first and is unchanged.

 d) SUMMARY. Per term: events, events with attendance, charges linked, and the
    dollars linked by committee.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ais_fmd.config.categories import COMMITTEE_BY_ID, LINE_BY_ID, RETIRED_LINES, current_committee_id
from ais_fmd.data.sqlite_backend import SqliteBackend
from ais_fmd.domain.events import (
    EVENT_KINDS,
    HIGH,
    MEDIUM,
    MERCHANT_KINDS,
    Event,
    _norm,
    _tokens,
    parse_schedule_workbook,
    spend_day,
    suggest_links,
)

ACTOR_EVENTS = "seed: event schedules"
ACTOR_LINKS = "seed: inferred links"

# Raw score floor handed to suggest_links. The rules score a same-day charge
# 1.0 on timing alone and add 0.7 (merchant named in the event), 0.25 (kind of
# merchant fits the kind of event) and 0.3 (already on the event's committee).
# 0.75 (the library default) let date-only matches through; after the content
# rule below the floor barely matters, but 1.05 keeps "within a day" matches
# (0.8) from needing two weak signals to qualify. Spot-check results are in the
# hand-off notes of 2026-11-27.
MIN_SCORE = 1.05

# Ledger buckets and treasurer-run lines: money moving, not event spending.
NOT_EVENT_SPENDING = {1, 2, 3, 11, 12, 17}

# A link must rest on the charge itself, not just "same day, same committee":
# the merchant named in the event, or a kind of merchant that fits the kind of
# event (the reason text says so), or a retired budget line that names the
# event (Passport -> a Passport outing, Formal -> a formal).
# Words in nearly every social's title say nothing about which one a charge paid for.
GENERIC_WORDS = {"social", "tab", "bar", "consulting", "committee", "watch", "happy", "hour", "midpoint", "orientation"}
NAMED_WORD = re.compile(r"“([^”]+)” is in the event's location or name")
KIND_SIGNAL = re.compile(r"food purchase|bar or drinks|venue or activity|printing", re.I)
LINE_WORDS = {16: "passport", 18: "formal", 14: "trip", 8: "gbm"}
RECURRING = re.compile(r"recurring payment|subscription|monthly fee", re.I)


def _has_content_signal(reason: str) -> bool:
    """The merchant is named in the event (a specific word), or its kind fits and the charge is not a late reimbursement."""
    named = NAMED_WORD.search(reason)
    if named and named.group(1).lower() not in GENERIC_WORDS:
        return True
    return bool(KIND_SIGNAL.search(reason)) and "Reimbursed" not in reason


def _line_names_event(line: int | None, event_title: str) -> bool:
    """`line` is the effective retired line (see effective_line), not the stored category."""
    return line in LINE_WORDS and LINE_WORDS[line] in event_title.split()


# Headcount form specs. A form is matched to its spec by a lower-case piece of
# its title; `include` words must all be in the event title (normalised), none
# of `exclude`. kind "signin": a check-in list, trusted over the schedule.
# kind "rsvp": expressions of intent. kind "program": enrolment, skipped.
FORM_SPECS = [
    {"title": "gbm #1 sign-in", "include": ["gbm", "1"], "exclude": [], "kind": "signin"},
    {"title": "semi-formal sign-up", "include": ["semi", "formal"], "exclude": [], "kind": "rsvp", "dates": True},
    {"title": "redneck wedding", "include": ["redneck"], "exclude": [], "kind": "rsvp"},
    {"title": "champagne and shackles", "include": ["champagne"], "exclude": [], "kind": "rsvp"},
    {"title": "s26 ais formal sign-up", "include": ["formal"], "exclude": ["semi"], "kind": "rsvp", "dates": True},
    {"title": "white lies", "include": ["white", "lies"], "exclude": [], "kind": "rsvp"},
    {"title": "in paradise - semi formal", "include": ["semi", "formal"], "exclude": [], "kind": "rsvp", "dates": True},
    {"title": "alumni weekend", "include": ["alumni"], "exclude": [], "kind": "rsvp"},
    {"title": "isom passport program", "kind": "program"},
    {"title": "senior week events", "kind": "multi"},
]
# Senior Week's one form asks about four events; (question word, event words).
SENIOR_WEEK_ACTIVITIES = [
    ("pool tournament", ["palamino"]),
    ("gingerbread", ["gingerbread"]),
    ("bar golf", ["bar", "golf"]),
    ("tailgate", ["tailgate"]),
]


# --- (0) fold the retired budget lines (sandbox only) ----------------------------------

ACTOR_FOLD = "seed: fold retired lines"
# Tables migration 017 repoints by committee_id (the sandbox may lack some).
FOLD_COMMITTEE_TABLES = ("merchants", "profiles", "committee_plan_lines", "budget_requests",
                         "reimbursements", "events")


def fold_retired_lines(backend: SqliteBackend, actor: str = ACTOR_FOLD) -> dict:
    """
    Apply migration 017 (ais_fmd/data/migrations/017_seven_committees.sql) to the
    SANDBOX SQLite file, step for step. It never touches Supabase.

    The live mirror is pre-017, so Formal, Passport and Meeting Food charges
    still sit on retired lines 18, 16 and 8 and a Membership VP (who sees
    committee 5 only) cannot see them. 017 does, in one transaction:
      1. transactions: budget_category -> the receiving committee, and purpose
         set to the old line's name where it was blank (an existing purpose is
         kept), per config.categories.RETIRED_LINES;
      2. committeebudgets: each retired line's term budget is ADDED into the
         receiving committee's (created if absent), then the retired rows go;
      3. merchants, profiles, committee_plan_lines, budget_requests,
         reimbursements and events: committee_id repointed;
      4. committee rows for the retired lines deleted, last.
    Re-running finds nothing on a retired line and changes nothing. One audit
    line records a run that moved anything. Returns what moved.
    """
    summary: dict = {"transactions": {}, "budgets_added": 0.0, "budget_rows": 0, "repointed": {}, "committees_deleted": 0}
    try:
        with backend._connect() as connection:  # noqa: SLF001
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for old, (new, purpose) in RETIRED_LINES.items():
                moved = connection.execute(
                    "UPDATE transactions SET purpose = COALESCE(NULLIF(purpose, ''), ?), budget_category = ? "
                    "WHERE budget_category = ?", (purpose, new, old)).rowcount
                if moved:
                    summary["transactions"][f"{old} {purpose} -> {new}"] = moved
            for old, (new, _) in RETIRED_LINES.items():
                for termid, amount in connection.execute(
                        "SELECT termid, SUM(budget_amount) FROM committeebudgets WHERE committeeid = ? GROUP BY termid",
                        (old,)).fetchall():
                    connection.execute(
                        "INSERT INTO committeebudgets (termid, committeeid, budget_amount) VALUES (?, ?, ?) "
                        "ON CONFLICT (termid, committeeid) DO UPDATE SET "
                        "budget_amount = COALESCE(committeebudgets.budget_amount, 0) + COALESCE(excluded.budget_amount, 0)",
                        (termid, new, amount))
                    summary["budgets_added"] += float(amount or 0)
                    summary["budget_rows"] += 1
                connection.execute("DELETE FROM committeebudgets WHERE committeeid = ?", (old,))
            for table in FOLD_COMMITTEE_TABLES:
                if table not in tables:
                    continue
                for old, (new, _) in RETIRED_LINES.items():
                    n = connection.execute(f"UPDATE {table} SET committee_id = ? WHERE committee_id = ?", (new, old)).rowcount
                    if n:
                        summary["repointed"][table] = summary["repointed"].get(table, 0) + n
            summary["committees_deleted"] = connection.execute(
                f"DELETE FROM committees WHERE CommitteeID IN ({', '.join('?' * len(RETIRED_LINES))})",
                tuple(RETIRED_LINES)).rowcount
            if summary["transactions"] or summary["budget_rows"] or summary["repointed"]:
                backend._audit(  # noqa: SLF001
                    connection, transaction_id=None, action="fold_retired_lines", actor=actor,
                    field="budget_category",
                    new_value=f"{sum(summary['transactions'].values())} charges, "
                              f"${summary['budgets_added']:,.0f} of budgets added")
            connection.commit()
    except sqlite3.Error as exc:
        summary["error"] = f"{type(exc).__name__}: {exc}"
    return summary


def effective_line(category: object, purpose: object) -> int | None:
    """
    The budget line a charge was booked to: its own category if that is a retired
    line, else the retired line whose name is its purpose (what a folded charge
    keeps), else None. Lets the link rules read "Passport" or "Formal" before and
    after the fold.
    """
    if not pd.isna(category) and int(category) in RETIRED_LINES:
        return int(category)
    text = str(purpose or "").strip().lower()
    return next((old for old, (_, name) in RETIRED_LINES.items() if text == name.lower()), None)


# --- (a) schedules -----------------------------------------------------------------

def _prepare_workbook(data: bytes) -> bytes:
    """Rename "Week" -> "Week/Date" and "Time" -> "Start Time" on header rows that lack them."""
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(data))
    for sheet in book.worksheets:
        for row in sheet.iter_rows(min_row=1, max_row=6):
            names = [_norm(c.value) for c in row]
            if "event title" not in names:
                continue
            for cell in row:
                name = _norm(cell.value)
                if name == "week" and "week date" not in names:
                    cell.value = "Week/Date"
                elif name == "time" and "start time" not in names:
                    cell.value = "Start Time"
            break
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _school_year(filename: str) -> tuple[int, int] | None:
    match = re.search(r"(\d{4})\s*-\s*(\d{4})", filename)
    return (int(match.group(1)), int(match.group(2))) if match else None


def _in_school_year(semester: str, years: tuple[int, int] | None) -> bool:
    if years is None:
        return True
    season, year = semester.split()
    return (season == "Fall" and int(year) == years[0]) or (season != "Fall" and int(year) == years[1])


def _workbook_order(path: Path) -> tuple[int, str]:
    return (0 if path.name.lower().startswith("membership") else 1, path.name)


def load_schedule_events(schedules: Path, terms: pd.DataFrame) -> tuple[list[Event], list[str]]:
    """Every distinct event across the workbooks, plus notes on what was skipped."""
    notes: list[str] = []
    semester_of = dict(zip(terms["TermID"].astype(str), terms["Semester"].astype(str)))
    chosen: dict[date, list[Event]] = defaultdict(list)
    for path in sorted(schedules.glob("*.xlsx"), key=_workbook_order):
        years = _school_year(path.name)
        try:
            result = parse_schedule_workbook(_prepare_workbook(path.read_bytes()), path.name, terms)
        except Exception as exc:  # noqa: BLE001 - one odd workbook must not stop the rest
            notes.append(f"{path.name}: unreadable ({type(exc).__name__}: {exc})")
            continue
        kept = dropped = 0
        for event in result.events:
            if not _in_school_year(semester_of.get(event.term_id or "", ""), years):
                dropped += 1
                continue
            same_day = chosen[event.event_date]
            mine = _norm(event.title)
            twin = next(
                (i for i, other in enumerate(same_day)
                 if _norm(other.title).startswith(mine) or mine.startswith(_norm(other.title))),
                None,
            )
            if twin is None:
                same_day.append(event)
                kept += 1
            elif len(event.title) > len(same_day[twin].title):
                same_day[twin] = event  # same event, fuller title
        if not result.events:
            notes.append(f"{path.name}: no dated events (summary list or unknown layout), skipped")
        elif dropped:
            notes.append(f"{path.name}: {dropped} rows outside its school year ignored")
        notes.extend(result.notes)
    events = sorted((e for day in chosen.values() for e in day), key=lambda e: (e.event_date, e.title))
    return events, notes


# --- (b) headcounts ----------------------------------------------------------------

def pick_event(events: pd.DataFrame, include: list[str], exclude: list[str], ref: date, kind: str):
    """
    The event a form belongs to: title has every `include` word and no `exclude`
    word, and falls near the form's own dates. A sign-in is within 3 days of
    its busiest day; an RSVP closes about when the event happens (late sign-ups run up to a week past it) and
    the event is within 35 days of the last response. Nearest wins; None if none.
    """
    best, best_gap = None, None
    for row in events.itertuples():
        words = _norm(row.title).split()
        has = lambda w: any(t == w or (len(w) >= 5 and t.startswith(w)) for t in words)  # noqa: E731
        if not all(has(w) for w in include) or any(w in words for w in exclude):
            continue
        day = pd.to_datetime(row.event_date).date()
        gap = (day - ref).days
        ok = abs(gap) <= 3 if kind == "signin" else -7 <= gap <= 35
        if ok and (best_gap is None or abs(gap) < abs(best_gap)):
            best, best_gap = row, gap
    return best


def _yes(value: object) -> bool:
    """An affirmative answer: not blank, no, not-able or maybe."""
    text = str(value or "").strip().lower()
    return bool(text) and text != "nan" and not re.match(r"(no\b|not\b|maybe|i will come but)", text)


def _respondents(frame: pd.DataFrame) -> pd.DataFrame:
    """Rows with a timestamp, one per person (email, else first+last name, else name)."""
    frame = frame[pd.to_datetime(frame["Timestamp"], errors="coerce").notna()].copy()
    lower = {c.lower(): c for c in frame.columns}
    if "email" in lower or "uf email" in lower:
        keys = frame[lower.get("email") or lower["uf email"]].astype(str).str.strip().str.lower()
    elif "first name" in lower and "last name" in lower:
        keys = (frame[lower["first name"]].astype(str) + " " + frame[lower["last name"]].astype(str)).map(_norm)
    else:
        name = next((c for c in frame.columns if "name" in c.lower()), None)
        keys = frame[name].map(_norm) if name else pd.Series(range(len(frame)), index=frame.index)
    frame["_who"] = keys
    return frame.drop_duplicates("_who", keep="last")


def build_headcounts(forms: dict[str, pd.DataFrame], events: pd.DataFrame) -> tuple[list[dict], list[str]]:
    """
    {form title: responses} + the event list -> aggregate rows. Only counts and
    the dominant date leave this function: no cell of any response is returned.
    """
    rows: list[dict] = []
    notes: list[str] = []
    for title, frame in forms.items():
        spec = next((s for s in FORM_SPECS if s["title"] in title.lower()), None)
        if spec is None:
            notes.append(f"{title}: no spec for this form, skipped")
            continue
        if spec["kind"] == "program":
            notes.append(f"{title}: program enrolment (members signing up for several outings), not one event; skipped")
            continue
        people = _respondents(frame)
        dates = pd.to_datetime(people["Timestamp"], errors="coerce")
        if spec["kind"] == "multi":
            ref = dates.max().date()
            for question, words in SENIOR_WEEK_ACTIVITIES:
                column = next((c for c in people.columns if question in c.lower()), None)
                event = pick_event(events, words, [], ref, "rsvp") if column else None
                if event is None:
                    notes.append(f"{title}: no event for '{question}'")
                    continue
                rows.append(_row(title, event, int(people[column].map(_yes).sum()), "yes answers to this activity, one per person"))
            continue
        ref = dates.dt.date.mode().iloc[0] if spec["kind"] == "signin" else dates.max().date()
        answer = next((c for c in people.columns if re.match(r"(will you be coming|are you coming|are you planning)", c.lower())), None)
        count = int(people[answer].map(_yes).sum()) if answer else len(people)
        method = "deduplicated check-in list" if spec["kind"] == "signin" else (
            "RSVPs answering yes (maybes left out), one per person" if answer else "sign-ups, one per person")
        if spec.get("dates"):
            date_col = next((c for c in people.columns if "bringing a date" in c.lower()), None)
            if date_col:
                count += int(people[date_col].astype(str).str.strip().str.lower().str.startswith("yes").sum())
                method += " plus guests answering yes to bringing a date"
        event = pick_event(events, spec["include"], spec["exclude"], ref, spec["kind"])
        if event is None:
            notes.append(f"{title}: no event matched around {ref}, skipped")
            continue
        rows.append(_row(title, event, count, method, spec["kind"]))
    return _merge_forms(rows), notes


def _row(form_title: str, event, headcount: int, method: str, kind: str = "rsvp") -> dict:
    return {
        "form_title": form_title,
        "event_title_match": str(event.title),
        "event_date": pd.to_datetime(event.event_date).date().isoformat(),
        "headcount": int(headcount),
        "method": method,
        "kind": kind,
    }


def _merge_forms(rows: list[dict]) -> list[dict]:
    """Two forms for one event (the old and UPDATED Redneck Wedding RSVP): keep the larger count."""
    best: dict[tuple, dict] = {}
    for row in rows:
        key = (row["event_date"], _norm(row["event_title_match"]))
        if key not in best or row["headcount"] > best[key]["headcount"]:
            best[key] = row
    return sorted(best.values(), key=lambda r: (r["event_date"], r["form_title"]))


def forms_from_folder(folder: Path) -> dict[str, pd.DataFrame]:
    return {p.stem: pd.read_csv(p, dtype=str) for p in sorted(folder.glob("*.csv"))}


def apply_headcounts(backend: SqliteBackend, rows: list[dict]) -> tuple[int, int, list[str]]:
    """(set, left as the schedule had it, notes)."""
    events = backend.fetch_events()
    applied = kept = 0
    notes: list[str] = []
    for row in rows:
        hit = events[(events["event_date"] == row["event_date"]) & (events["title"] == row["event_title_match"])]
        if hit.empty:
            notes.append(f"headcount for '{row['event_title_match']}' {row['event_date']}: event not in the database")
            continue
        event = hit.iloc[0]
        current = None if pd.isna(event["attendance"]) else int(event["attendance"])
        ours = event["attendance_source"] == "form responses"
        if current is not None and not ours and row.get("kind") != "signin":
            kept += 1  # the schedule's own number stands
            continue
        if current == row["headcount"] and ours:
            continue  # already applied on an earlier run
        backend.set_event_attendance(int(event["event_id"]), row["headcount"], "form responses", ACTOR_EVENTS)
        applied += 1
    return applied, kept, notes


# --- (c) links ----------------------------------------------------------------------

def _without_rejected(backend: SqliteBackend, links: list[dict], dropped: dict) -> tuple[list[dict], dict]:
    """Drop pairs a VP rejected: a disputed link is never proposed again."""
    try:
        rejected = backend.load_link_rejections()
    except Exception:  # noqa: BLE001 - a database from before the rejections table
        return links, dropped
    if rejected.empty:
        return links, dropped
    pairs = {(int(t), int(e)) for t, e in zip(rejected["transaction_id"], rejected["event_id"])}
    kept = [l for l in links if (int(l["transaction_id"]), int(l["event_id"])) not in pairs]
    if len(kept) != len(links):
        dropped = {**dropped, "rejected by a VP": len(links) - len(kept)}
    return kept, dropped


def infer_links(backend: SqliteBackend) -> tuple[list[dict], dict]:
    """The inferred links the rules justify for charges with no link yet, and counts of what was dropped."""
    transactions = backend.fetch_transactions()
    events = backend.fetch_events()
    if transactions.empty or events.empty:
        return [], {}
    skip = transactions["budget_category"].map(lambda c: not pd.isna(c) and int(c) in NOT_EVENT_SPENDING)
    scored = transactions[~skip].copy()
    # Retired lines are scored as the committee they fold into; the stored value is untouched.
    scored["budget_category"] = scored["budget_category"].map(current_committee_id)
    suggestions = suggest_links(
        scored, events, backend.fetch_event_links(), backend.fetch_committees(), minimum=MIN_SCORE
    )
    dropped = Counter()
    links = []
    stored = transactions.set_index("transactionid")
    titles = events.set_index("event_id")["title"].map(_norm)
    for s in suggestions:
        txn = stored.loc[s.transaction_id]
        if s.confidence not in (HIGH, MEDIUM):
            dropped["tied between two events"] += 1
        elif RECURRING.search(str(txn["details"] or "")):
            dropped["subscription or recurring payment"] += 1
        elif not (_has_content_signal(s.reason)
                  or _line_names_event(effective_line(txn["budget_category"], txn["purpose"]), titles[s.event_id])):
            dropped["date and committee only"] += 1
        else:
            links.append({
                "transaction_id": s.transaction_id,
                "event_id": s.event_id,
                "confidence": min(1.0, round(s.score / 2, 2)),
                "reason": s.reason,
            })
    return _without_rejected(backend, links, dict(dropped))


# --- (c2) tier 2: "Likely" links ------------------------------------------------------
#
# Tier 1 only keeps what the rules can defend, which leaves most GBM food
# unlinked and starves the planner's per-event averages. Tier 2 proposes a link
# for a still-unlinked charge on a Membership or Consulting line (retired lines
# included, via current_committee_id) when ALL of these hold:
#   - spent the day of the event or 1-3 days before it (or, for a reimbursement,
#     up to 14 days after);
#   - the merchant's kind fits the event's kind (groceries/restaurants for a
#     GBM, meeting, social or coffee; a bar for a tab, social, tailgate or
#     watch party; a venue or tickets for a formal, passport outing or game);
#   - the event is on the same committee as the charge;
#   - no other event of that committee in the same window is as near (a tie
#     means "one of these", which is not worth proposing).
# Confidence is 0.35, +0.05 for the same day, +0.05 when the stored budget line
# itself names the event (Passport line -> a Passport outing), +0.05 when a
# specific word of the merchant is also in the event; never above 0.5.
# The reason starts "Likely: " so screens can show these dashed and tell them
# from tier 1. They are proposals for a VP to confirm; confirming upgrades them.

TIER2_COMMITTEES = {5, 6, 7}  # 6: Operations runs GBMs and buys their food (2026-12-01)
TIER2_MERCHANTS: dict[str, tuple[str, ...]] = {
    "food": MERCHANT_KINDS["food"] + ("panda express", "piesano", "huey magoo", "mi apa", "chick fil a",
                                      "instacart", "ezcater", "doordash", "grubhub", "bagel", "grill",
                                      "kitchen", "cafe", "cantina", "subway", "mcdonald", "taco", "wing",
                                      "dollar tree", "dollar general", "sam's club", "sams club", "aldi",
                                      "raising cane", "boca fiesta", "samurai", "japanese", "wal-mart", "sushi",
                                      "bbq", "burger", "restaurant", "lil rudy", "gator beverage", "tommyknocker",
                                      "tst*", "sq *", "food", "snack"),
    "bar": MERCHANT_KINDS["bar"] + ("macdinton", "first magnitud", "saloon", "brew",
                                      "arcade bar", "tommyknocker", "tst*", "sq *", "drinks", "tab"),
    "venue": MERCHANT_KINDS["venue"] + ("eventbrite", "ticket", "grove", "beach gnv", "hotel"),
}
TIER2_EVENTS: dict[str, tuple[str, ...]] = {
    "food": EVENT_KINDS["food"] + ("social", "dinner", "lunch", "potluck", "orientation", "yoga",
                                   "committee meeting", "welcome", "kickoff", "bagel"),
    "bar": EVENT_KINDS["bar"] + ("watch", "crawl", "bar golf", "pregame", "happy hour"),
    "venue": EVENT_KINDS["venue"] + ("formal", "passport", "football", "soccer", "scavenger"),
}
# A retired budget line says what the money was for even when the merchant is unfamiliar.
LINE_KIND = {8: "food"}
KIND_PHRASE = {"food": "a food purchase for a meal or meeting", "bar": "a bar or drinks purchase for a social",
               "venue": "a venue or ticket charge for an outing"}
TIER2_WINDOW_BEFORE, TIER2_REIMBURSE_DAYS = 3, 14
LIKELY = "Likely: "


def _fits(text: str, table: dict[str, tuple[str, ...]]) -> set[str]:
    lowered = _norm(text)
    return {kind for kind, needles in table.items() if any(_norm(n) in lowered for n in needles if _norm(n))}


# --- (c3) tier 3: late reimbursements ---------------------------------------------------
#
# Members are paid back by Zelle weeks after an event, often in one batch
# (2026-12-01: Consulting's gas and lunch for presentations, reimbursed ~10
# weeks later). Tiers 1 and 2 look 14 days past an event at most, so these
# stayed loose. Two rules, both on unlinked outflows:
#   memo date  the memo names a date ("Consulting Final Presentations 11/26",
#              "lunch 1/31", "for 03/07"): link to that committee's event within
#              4 days of it, in the 120 days before the payment. Confidence 0.8.
#   batch      a Zelle / reimbursement with no date: the committee's most recent
#              event in the 100 days before it, preferring one whose kind the
#              purpose names (travel -> presentations). Confidence 0.4, "Likely:".
LATE_WINDOW_DAYS = 100
MEMO_WINDOW_DAYS = 120
_MEMO_DATE = re.compile(r"(?<![\d/])(1[0-2]|0?[1-9])/([12]\d|3[01]|0?[1-9])(?![\d/])")
_REIMBURSE = re.compile(r"reimburs|zelle to|venmo", re.I)
_PRESENT = re.compile(r"present|midpoint|final", re.I)


def infer_reimbursement_links(backend: SqliteBackend) -> tuple[list[dict], dict]:
    from ais_fmd.domain.event_ownership import charge_committee

    transactions = backend.fetch_transactions()
    events = backend.fetch_events()
    linked = set(backend.fetch_event_links()["transaction_id"].astype(int)) if not backend.fetch_event_links().empty else set()
    events = events.assign(day=pd.to_datetime(events["event_date"], errors="coerce").dt.date).dropna(subset=["day"])
    dropped = Counter()
    links = []
    for txn in transactions.itertuples():
        amount = pd.to_numeric(txn.amount, errors="coerce")
        if pd.isna(amount) or amount >= 0 or int(txn.transactionid) in linked or pd.isna(txn.budget_category):
            continue
        if int(txn.budget_category) in NOT_EVENT_SPENDING:
            continue
        details = str(txn.details or "")
        purpose = str(txn.purpose or "")
        if not (_REIMBURSE.search(details) or "reimburs" in purpose.lower()):
            continue
        posted = pd.to_datetime(txn.transaction_date, errors="coerce")
        if pd.isna(posted):
            continue
        paid = posted.date()
        committee = charge_committee(txn.budget_category, txn.purpose)
        mine = events[pd.to_numeric(events["committee_id"], errors="coerce") == committee]
        # 1. a date in the memo (skip the bank's own "ON 02/04" posting date)
        memo = re.sub(r"\bON \d{1,2}/\d{1,2}\b", " ", details, flags=re.I)
        hit = None
        for month, day in _MEMO_DATE.findall(memo):
            for year in (paid.year, paid.year - 1):
                try:
                    named = date(year, int(month), int(day))
                except ValueError:
                    continue
                if not (0 <= (paid - named).days <= MEMO_WINDOW_DAYS):
                    continue
                near = mine[(mine["day"] >= named - timedelta(days=4)) & (mine["day"] <= named + timedelta(days=4))]
                if len(near):
                    hit = (near.iloc[0], 0.8, f"the payment's memo names {int(month)}/{int(day)}, the day of this event")
                break
            if hit:
                break
        # 2. a batch reimbursement with no usable date
        if hit is None:
            before = mine[(mine["day"] < paid) & (mine["day"] >= paid - timedelta(days=LATE_WINDOW_DAYS))]
            if before.empty:
                dropped["no event of that committee in the 100 days before"] += 1
                continue
            if "travel" in purpose.lower() or _PRESENT.search(details):
                talks = before[before["title"].str.contains(_PRESENT, na=False)]
                before = talks if len(talks) else before
            event = before.sort_values("day").iloc[-1]
            hit = (event, 0.4, f"Likely: a reimbursement paid {(paid - event['day']).days} days after "
                               "this event, the committee's latest one before it")
        event, confidence, reason = hit
        links.append({"transaction_id": int(txn.transactionid), "event_id": int(event["event_id"]),
                      "confidence": confidence, "reason": reason})
    return _without_rejected(backend, links, dict(dropped))


def infer_likely_links(backend: SqliteBackend) -> tuple[list[dict], dict]:
    """Tier-2 proposals for charges that still have no link. Run after tier 1 is stored."""
    transactions, events = backend.fetch_transactions(), backend.fetch_events()
    if transactions.empty or events.empty:
        return [], {}
    existing = backend.fetch_event_links()
    linked = set(existing["transaction_id"].astype(int)) if not existing.empty else set()
    committee_names = backend.fetch_committees()
    names = dict(zip(committee_names["CommitteeID"].astype(int), committee_names["Committee_Name"].astype(str)))
    rows = [
        {"id": int(e.event_id), "day": pd.to_datetime(e.event_date).date(), "title": str(e.title),
         "text": f"{e.title} {e.location or ''}", "committee": None if pd.isna(e.committee_id) else int(e.committee_id)}
        for e in events.itertuples()
    ]
    dropped = Counter()
    links = []
    for txn in transactions.itertuples():
        amount = pd.to_numeric(txn.amount, errors="coerce")
        if pd.isna(amount) or amount >= 0 or int(txn.transactionid) in linked or pd.isna(txn.budget_category):
            continue
        category = int(txn.budget_category)
        committee = current_committee_id(category)
        if category in NOT_EVENT_SPENDING or committee not in TIER2_COMMITTEES:
            continue
        details = str(txn.details or "")
        if RECURRING.search(details):
            dropped["subscription or recurring payment"] += 1
            continue
        posted = pd.to_datetime(txn.transaction_date, errors="coerce")
        if pd.isna(posted):
            continue
        day = spend_day(details, posted.date())
        reimbursement = "reimburse" in details.lower() or details.upper().startswith(("ZELLE", "VENMO"))
        windowed = []
        for event in rows:
            if event["committee"] != committee:
                continue
            gap = (day - event["day"]).days  # negative: spent before the event
            if -TIER2_WINDOW_BEFORE <= gap <= 0 or (reimbursement and 0 < gap <= TIER2_REIMBURSE_DAYS):
                windowed.append((abs(gap), gap, event))
        if not windowed:
            continue
        line = effective_line(category, txn.purpose)
        merchant = _fits(details, TIER2_MERCHANTS) | ({LINE_KIND[line]} if line in LINE_KIND else set())
        fitting = sorted(((a, g, ev) for a, g, ev in windowed
                          if merchant & _fits(ev["text"], TIER2_EVENTS)), key=lambda x: x[0])
        if not fitting:
            dropped["merchant kind does not fit the event"] += 1
            continue
        best_gap, gap, best = fitting[0]
        if any(a <= best_gap for a, _, ev in fitting if ev["id"] != best["id"]):
            dropped["tied with another event"] += 1
            continue
        kind = sorted(merchant & _fits(best["text"], TIER2_EVENTS))[0]
        confidence = (0.35 + (0.05 if gap == 0 else 0)
                      + (0.05 if _line_names_event(line, _norm(best["title"])) else 0)
                      + (0.05 if _tokens(details) & _tokens(best["text"]) else 0))
        when = "same day" if gap == 0 else (f"{-gap} day{'s' if gap < -1 else ''} before" if gap < 0
                                            else f"reimbursed {gap} days after")
        links.append({
            "transaction_id": int(txn.transactionid),
            "event_id": best["id"],
            "confidence": round(min(0.5, confidence), 2),
            "reason": f"{LIKELY}{when}; {KIND_PHRASE[kind]}; the nearest {names.get(committee, 'same-committee')} event.",
        })
    return _without_rejected(backend, links, dict(dropped))


# --- (d) summary --------------------------------------------------------------------

# --- (d) game days and the idea list ------------------------------------------------

ACTOR_GAMES = "seed:game_schedule"
IDEA_SHEET = "Fall Idea List"
FALL_2027_NOTE = "Partial; full 2027 schedule not published (2026-12-01)"
# UF's published 2027 games so far: (date or None for "not announced yet", opponent, venue, note)
FALL_2027_GAMES = [
    ("2027-09-04", "South Alabama", "home", None),
    ("2027-09-11", "Charleston Southern", "home", None),
    (None, "LSU", "home", None),
    (None, "Kentucky", "home", None),
    (None, "Tennessee", "away", None),
    (None, "Georgia", "neutral", "Tampa"),
    ("2027-11-27", "Florida State", "home", None),
]


def fall_2026_games(backend: SqliteBackend) -> list[dict]:
    """Last fall's real games, read off the club calendar: a tailgate was a home game, a watch party an away one."""
    from ais_fmd.domain.event_ideas import event_kind
    events = backend.fetch_events()
    rows: dict[str, dict] = {}
    if events.empty:
        return []
    for when, title in zip(events["event_date"].astype(str), events["title"].astype(str)):
        if not ("2026-08-15" <= when[:10] <= "2026-12-15"):
            continue
        kind, opponent = event_kind(title)
        opponent = (opponent or "").strip()
        if kind not in ("Tailgate", "Watch party", "Away game") or not opponent:
            continue
        venue = "home" if kind == "Tailgate" else "away"
        if re.search(r"florida\s*georgia|georgia", opponent, re.I):
            opponent, venue = "Georgia", "neutral"
        name = " ".join(w if w.isupper() else w.capitalize() for w in opponent.split())
        rows.setdefault(name.lower(), {"game_date": when[:10], "opponent": name, "venue": venue,
                                       "sport": "football", "note": f"From the club calendar: {title}"[:200],
                                       "source": "seed"})
    return sorted(rows.values(), key=lambda r: r["game_date"])


def read_idea_list(schedules: Path) -> list[dict]:
    """The Membership workbook's 'Fall Idea List' sheet: one row per idea, with whether it was done."""
    rows: list[dict] = []
    for path in sorted(schedules.glob("membership_*.xlsx"), reverse=True):
        try:
            frame = pd.read_excel(path, sheet_name=IDEA_SHEET, header=1)
        except Exception:  # noqa: BLE001 - no such sheet in that workbook
            continue
        frame.columns = [str(c).strip().lower() for c in frame.columns]
        if "idea" not in frame.columns:
            continue
        done_col = next((c for c in frame.columns if c.startswith("have we done")), None)
        for _, row in frame.iterrows():
            idea = " ".join(str(row.get("idea") or "").split())
            if not idea or idea.lower() == "nan":
                continue
            done = bool(row.get(done_col)) if done_col and not pd.isna(row.get(done_col)) else False
            rows.append({"idea": idea, "done": done, "source": "seed"})
        break
    return rows


def seed_games_and_ideas(backend: SqliteBackend, sources: Path) -> list[str]:
    """Save Fall 2026 (from the calendar) and Fall 2027 (as published) schedules, and the Membership idea list."""
    notes: list[str] = []
    saved = backend.save_game_schedule("Fall 2026", fall_2026_games(backend), ACTOR_GAMES)
    notes.append(f"game days   : Fall 2026 {saved.updated} from the club calendar" + (f" ({saved.error})" if saved.error else ""))
    rows = [{"game_date": d, "opponent": o, "venue": v, "sport": "football",
             "note": " ; ".join(x for x in (n, None if d else "Date to be announced", FALL_2027_NOTE) if x)[:200],
             "source": "seed"} for d, o, v, n in FALL_2027_GAMES]
    saved = backend.save_game_schedule("Fall 2027", rows, ACTOR_GAMES)
    notes.append(f"game days   : Fall 2027 {saved.updated} published so far" + (f" ({saved.error})" if saved.error else ""))
    ideas = read_idea_list(sources / "schedules")
    stored = backend.replace_event_ideas(5, "Fall", ideas, ACTOR_GAMES)
    notes.append(f"idea list   : {len(ideas)} Membership ideas ({sum(1 for i in ideas if not i['done'])} not done yet)"
                 + (f" ({stored.error})" if stored.error else ""))
    return notes


def print_summary(backend: SqliteBackend) -> None:
    events, links = backend.fetch_events(), backend.fetch_event_links()
    transactions = backend.fetch_transactions()
    terms = backend.fetch_terms().sort_values("start_date")
    charges = transactions.merge(links[["transaction_id", "event_id", "status"]], left_on="transactionid",
                                 right_on="transaction_id") if not links.empty else transactions.iloc[0:0]
    if not charges.empty:
        charges = charges.merge(events[["event_id", "term_id"]], on="event_id")
    print(f"\n{'term':6} {'events':>6} {'w/ headcount':>12} {'linked':>7} {'$ linked':>10}   $ by committee")
    for term in terms.itertuples():
        mine = events[events["term_id"] == term.TermID]
        got = charges[charges["term_id"] == term.TermID] if not charges.empty else charges
        by_committee: dict[str, float] = defaultdict(float)
        for row in got.itertuples():
            cid = current_committee_id(row.budget_category)
            name = COMMITTEE_BY_ID[cid].name if cid in COMMITTEE_BY_ID else LINE_BY_ID.get(cid, None) and LINE_BY_ID[cid].name or "uncategorized"
            by_committee[name] += -float(row.amount)
        spread = ", ".join(f"{k} ${v:,.0f}" for k, v in sorted(by_committee.items(), key=lambda kv: -kv[1]))
        print(f"{term.TermID:6} {len(mine):>6} {int(mine['attendance'].notna().sum()):>12} {len(got):>7} "
              f"{-got['amount'].astype(float).sum() if len(got) else 0:>10,.0f}   {spread}")
    if not links.empty:
        print("link status:", dict(links["status"].value_counts()))


# --- main -----------------------------------------------------------------------------

def print_fold(summary: dict) -> None:
    if summary.get("error"):
        print("fold failed (nothing changed):", summary["error"])
        return
    moved = sum(summary["transactions"].values())
    print(f"fold 017    : {moved} charges moved off retired lines" if moved else "fold 017    : nothing to move")
    for line, n in summary["transactions"].items():
        print(f"    line {line}: {n}")
    if summary["budget_rows"]:
        print(f"    budgets: ${summary['budgets_added']:,.0f} added across {summary['budget_rows']} term rows")
    if summary["repointed"]:
        print(f"    repointed: {summary['repointed']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--db", help="sandbox database (default: the sandbox path in settings)")
    parser.add_argument("--sources", default="sandbox_data/sources")
    parser.add_argument("--fold-retired-lines", action="store_true",
                        help="only apply migration 017's retired-line fold to the sandbox DB, then exit")
    parser.add_argument("--skip-fold", action="store_true",
                        help="do not run the fold as step 0 (the seed runs it by default)")
    parser.add_argument("--games", action="store_true",
                        help="only seed the Fall 2026/2027 game schedules and the Membership idea list, then exit")
    parser.add_argument("--build-headcounts", metavar="FORMS_DIR",
                        help="write form_headcounts.json from a folder of '<form title>.csv' exports, then exit")
    args = parser.parse_args(argv)
    sources = Path(args.sources)
    backend = SqliteBackend(Path(args.db)) if args.db else SqliteBackend()
    terms = backend.fetch_terms()

    if args.build_headcounts:
        events, _ = load_schedule_events(sources / "schedules", terms)
        frame = pd.DataFrame([{"event_date": e.event_date.isoformat(), "title": e.title} for e in events])
        rows, notes = build_headcounts(forms_from_folder(Path(args.build_headcounts)), frame)
        (sources / "form_headcounts.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
        print(f"wrote {len(rows)} headcounts to {sources / 'form_headcounts.json'}")
        for note in notes:
            print("  note:", note)
        return 0

    if args.games:
        for line in seed_games_and_ideas(backend, sources):
            print(line)
        return 0

    if args.fold_retired_lines:
        summary = fold_retired_lines(backend)
        print_fold(summary)
        return 1 if summary.get("error") else 0

    if terms.empty or backend.fetch_transactions().empty:
        print("the sandbox has no terms/charges: run scripts/mirror_supabase.py first")
        return 1

    if not args.skip_fold:
        print_fold(fold_retired_lines(backend))

    events, notes = load_schedule_events(sources / "schedules", terms)
    result = backend.sync_events([e.as_row() for e in events], ACTOR_EVENTS)
    if result.error:
        print("events failed:", result.error)
        return 1
    print(f"events      : {len(events)} read, {result.updated} new, {result.unchanged} already there")
    for note in notes:
        print("  note:", note)

    headcounts = sources / "form_headcounts.json"
    if headcounts.exists():
        applied, kept, hnotes = apply_headcounts(backend, json.loads(headcounts.read_text(encoding="utf-8")))
        print(f"headcounts  : {applied} set from form responses, {kept} left as the schedule had them")
        for note in hnotes:
            print("  note:", note)

    links, dropped = infer_links(backend)
    stored = backend.record_inferred_links(links, ACTOR_LINKS)
    if stored.error:
        print("links failed:", stored.error)
        return 1
    print(f"links       : {stored.updated} new inferred, {stored.unchanged} already linked; "
          f"dropped {dropped or 'none'}")
    # Who runs each kind of event, from how the linked charges were categorized
    # (domain/event_ownership.py), before tier 2 matches charges to events by committee.
    from ais_fmd.domain import event_ownership

    events_now = backend.fetch_events()
    owners = event_ownership.kind_owners(events_now, backend.fetch_transactions(), backend.fetch_event_links())
    moved = event_ownership.assign(events_now, owners)
    changed = moved[moved["committee_id"] != events_now["committee_id"]]
    if not changed.empty:
        fields = ("external_key", *backend.EVENT_FIELDS)
        backend.sync_events([{f: row.get(f) for f in fields} for row in changed.to_dict("records")], ACTOR_EVENTS)
    print(f"owners      : {len(changed)} events moved to the committee that pays for them; "
          + ", ".join(f"{k} -> {o.committee_id}" for k, o in sorted(owners.items())))
    likely, dropped2 = infer_likely_links(backend)
    stored2 = backend.record_inferred_links(likely, ACTOR_LINKS)
    if stored2.error:
        print("tier-2 links failed:", stored2.error)
        return 1
    print(f"likely links: {stored2.updated} new tier-2 proposals (confidence 0.35-0.5), "
          f"{stored2.unchanged} already linked; dropped {dropped2 or 'none'}")
    late, dropped3 = infer_reimbursement_links(backend)
    stored3 = backend.record_inferred_links(late, ACTOR_LINKS)
    print(f"reimbursed  : {stored3.updated} late reimbursements linked to their event, "
          f"{stored3.unchanged} already linked; dropped {dropped3 or 'none'}")
    for line in seed_games_and_ideas(backend, sources):
        print(line)
    print_summary(backend)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
