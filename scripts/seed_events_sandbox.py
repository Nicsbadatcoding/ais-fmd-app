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

 d) SUMMARY. Per term: events, events with attendance, charges linked, and the
    dollars linked by committee.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ais_fmd.config.categories import COMMITTEE_BY_ID, LINE_BY_ID, current_committee_id
from ais_fmd.data.sqlite_backend import SqliteBackend
from ais_fmd.domain.events import (
    HIGH,
    MEDIUM,
    Event,
    _norm,
    parse_schedule_workbook,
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


def _line_names_event(category: object, event_title: str) -> bool:
    if pd.isna(category) or int(category) not in LINE_WORDS:
        return False
    return LINE_WORDS[int(category)] in event_title.split()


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
        elif not (_has_content_signal(s.reason) or _line_names_event(txn["budget_category"], titles[s.event_id])):
            dropped["date and committee only"] += 1
        else:
            links.append({
                "transaction_id": s.transaction_id,
                "event_id": s.event_id,
                "confidence": min(1.0, round(s.score / 2, 2)),
                "reason": s.reason,
            })
    return links, dict(dropped)


# --- (d) summary --------------------------------------------------------------------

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

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--db", help="sandbox database (default: the sandbox path in settings)")
    parser.add_argument("--sources", default="sandbox_data/sources")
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

    if terms.empty or backend.fetch_transactions().empty:
        print("the sandbox has no terms/charges: run scripts/mirror_supabase.py first")
        return 1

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
    print_summary(backend)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
