"""scripts/seed_events_sandbox.py: schedules -> events, form counts -> attendance, rules -> inferred links."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from ais_fmd.config.categories import BUDGET_LINES
from ais_fmd.data.sqlite_backend import SqliteBackend
from ais_fmd.domain.dedupe import split_new_and_duplicate

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed_events_sandbox.py"
spec = importlib.util.spec_from_file_location("seed_events_sandbox", SCRIPT)
seed = importlib.util.module_from_spec(spec)
sys.modules["seed_events_sandbox"] = seed
spec.loader.exec_module(seed)

HEADERS = [None, "Week", "Event Title", "Progress", "Location", "Time", "Owner", "Audience", "Attendance", "Event Description"]


def _workbook(sheet: str, rows: list[list]) -> bytes:
    frame = pd.DataFrame([[None, f"{sheet} schedule"] + [None] * 8, HEADERS, *rows])
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer) as writer:
        frame.to_excel(writer, sheet_name=sheet, header=False, index=False)
    return buffer.getvalue()


def _row(day: datetime, title: str, location=None, attendance=None):
    return [None, day, title, "Finalized", location, None, "Owner", "General Body", attendance, None]


@pytest.fixture
def world(tmp_path):
    """A sandbox with two terms, a few charges, and synthetic schedule workbooks."""
    backend = SqliteBackend(tmp_path / "seed.db")
    with backend._connect() as connection:  # noqa: SLF001
        connection.executemany(
            "INSERT OR REPLACE INTO committees (CommitteeID, Committee_Name, Committee_Type) VALUES (?, ?, ?)",
            [(c.id, c.name, c.kind) for c in BUDGET_LINES],
        )
        connection.commit()
    backend.insert_term("FA24", "Fall 2024", "2024-05-06", "2024-12-16", "t")
    backend.insert_term("SP25", "Spring 2025", "2024-12-17", "2025-05-05", "t")
    schedules = tmp_path / "sources" / "schedules"
    schedules.mkdir(parents=True)
    # The "Week" / "Time" header names are the 2024-2025 layout; the Fall 2025 sheet is a stray draft.
    (schedules / "ais_2024-2025.xlsx").write_bytes(_workbook("Fall 2024", [
        _row(datetime(2024, 9, 4), "GBM 2", "Hough 120", attendance=70),
        _row(datetime(2024, 9, 12), "Bar Tab", "MacDintons"),
        _row(datetime(2024, 9, 12), "Bar Tab at Macdintons"),  # the same event, fuller title (another workbook)
    ]))
    (schedules / "membership_2024-2025.xlsx").write_bytes(_workbook("Fall 2024", [
        _row(datetime(2024, 9, 12), "Bar Tab", "MacDintons"),
    ]))
    rows = [
        {"transaction_date": "2024-09-13", "amount": -141.0, "budget_category": 5, "purpose": None,
         "details": "PURCHASE AUTHORIZED ON 09/12 TST*MACDINTONS GAI Gainesville FL", "account": "Wells"},
        {"transaction_date": "2024-09-13", "amount": -25.0, "budget_category": 5, "purpose": None,
         "details": "PURCHASE AUTHORIZED ON 09/12 SOME OTHER STORE", "account": "Wells"},
        {"transaction_date": "2024-09-05", "amount": 500.0, "budget_category": 1, "purpose": None,
         "details": "DUES PAYMENT", "account": "Venmo"},
    ]
    receipt = backend.insert_transactions(split_new_and_duplicate(rows, []).new, "test", "t")
    assert receipt.ok, receipt.error
    return backend, tmp_path / "sources"


def _seed_events(backend, sources):
    events, notes = seed.load_schedule_events(sources / "schedules", backend.fetch_terms())
    backend.sync_events([e.as_row() for e in events], seed.ACTOR_EVENTS)
    return events, notes


def test_old_layout_workbook_reads_and_the_same_event_counts_once(world):
    backend, sources = world
    events, _ = _seed_events(backend, sources)
    assert sorted(e.title for e in events) == ["Bar Tab at Macdintons", "GBM 2"]  # fuller title kept, one event
    assert next(e for e in events if e.title == "GBM 2").attendance == 70


def test_workbook_only_supplies_its_own_school_year(world):
    backend, sources = world
    (sources / "schedules" / "ais_2024-2025.xlsx").write_bytes(_workbook("Fall 2025", [
        _row(datetime(2025, 9, 3), "Stray draft event"),
    ]))
    backend.insert_term("FA25", "Fall 2025", "2025-08-18", "2025-12-12", "t")
    events, notes = seed.load_schedule_events(sources / "schedules", backend.fetch_terms())
    assert "Stray draft event" not in [e.title for e in events]
    assert any("outside its school year" in n for n in notes)


def test_seeding_twice_adds_nothing(world):
    backend, sources = world
    _seed_events(backend, sources)
    links, _ = seed.infer_links(backend)
    first = backend.record_inferred_links(links, seed.ACTOR_LINKS)
    assert first.updated >= 1

    events_before, links_before = len(backend.fetch_events()), len(backend.fetch_event_links())
    again, _ = _seed_events(backend, sources)
    links2, _ = seed.infer_links(backend)
    second = backend.record_inferred_links(links2, seed.ACTOR_LINKS)
    assert second.updated == 0
    assert (len(backend.fetch_events()), len(backend.fetch_event_links())) == (events_before, links_before)


def test_inferred_links_never_overwrite_a_confirmed_link(world):
    backend, sources = world
    _seed_events(backend, sources)
    events = backend.fetch_events()
    gbm = int(events[events["title"] == "GBM 2"]["event_id"].iloc[0])
    tab_txn = int(backend.fetch_transactions().query("amount == -141.0")["transactionid"].iloc[0])
    backend.link_transactions_to_events([(tab_txn, gbm)], "treasurer@x")  # a person says: it was the GBM

    links, _ = seed.infer_links(backend)
    assert tab_txn not in {link["transaction_id"] for link in links}
    backend.record_inferred_links(links, seed.ACTOR_LINKS)
    stored = backend.fetch_event_links().set_index("transaction_id").loc[tab_txn]
    assert int(stored["event_id"]) == gbm and stored["status"] == "confirmed"


def test_only_charges_the_rules_can_defend_are_linked_and_ledger_rows_never(world):
    backend, sources = world
    _seed_events(backend, sources)
    links, dropped = seed.infer_links(backend)
    linked = backend.fetch_transactions().set_index("transactionid").loc[[l["transaction_id"] for l in links]]
    assert linked["amount"].tolist() == [-141.0]  # the bar tab, not the unnamed store or the dues credit
    assert 0 < links[0]["confidence"] <= 1 and "Macdintons" in links[0]["reason"]
    assert dropped.get("date and committee only") == 1


def test_a_form_count_fills_the_right_event_and_a_signin_overrides_the_schedule(world):
    backend, sources = world
    _seed_events(backend, sources)
    events = backend.fetch_events()
    forms = {
        "Fall 24 AIS GBM #1 Sign-in (Responses)": pd.DataFrame({
            "Timestamp": ["2024-09-04 18:31:00"] * 3 + ["2024-09-04 18:40:00"],
            "First Name": ["A", "B", "C", "A"], "Last Name": ["X", "Y", "Z", "X"],
            "UF Email": ["a@u.edu", "b@u.edu", "c@u.edu", "a@u.edu"],  # one duplicate submission
        }),
        "Parties RSVP Bar Tab (Responses)": pd.DataFrame({"Timestamp": ["2024-09-01"], "Name": ["P Q"]}),
    }
    # The form's own words pick the spec; give the synthetic sign-in an event it can match.
    seed.FORM_SPECS.insert(0, {"title": "fall 24 ais gbm #1", "include": ["gbm"], "exclude": [], "kind": "signin"})
    try:
        rows, notes = seed.build_headcounts(forms, events)
    finally:
        seed.FORM_SPECS.pop(0)
    assert len(rows) == 1 and rows[0]["event_title_match"] == "GBM 2" and rows[0]["headcount"] == 3
    assert rows[0]["event_date"] == "2024-09-04"
    assert any("no spec" in n for n in notes)

    applied, kept, _ = seed.apply_headcounts(backend, rows)
    stored = backend.fetch_events().set_index("title").loc["GBM 2"]
    assert (applied, kept) == (1, 0) and int(stored["attendance"]) == 3
    assert stored["attendance_source"] == "form responses"  # the check-in beat the schedule's 70
    assert seed.apply_headcounts(backend, rows)[0] == 0  # idempotent


def test_an_rsvp_count_does_not_replace_the_schedules_number(world):
    backend, sources = world
    _seed_events(backend, sources)
    row = {"event_title_match": "GBM 2", "event_date": "2024-09-04", "headcount": 12, "kind": "rsvp",
           "form_title": "x", "method": "x"}
    applied, kept, _ = seed.apply_headcounts(backend, [row])
    assert (applied, kept) == (0, 1)
    assert int(backend.fetch_events().set_index("title").loc["GBM 2"]["attendance"]) == 70


def test_two_events_with_similar_names_pick_the_one_nearest_the_form_dates():
    events = pd.DataFrame([
        {"event_date": "2026-04-09", "title": "Formal"},
        {"event_date": "2026-11-05", "title": "Semi-formal"},
        {"event_date": "2026-11-13", "title": "Formal"},
    ])
    from datetime import date
    assert seed.pick_event(events, ["formal"], ["semi"], date(2026, 4, 13), "rsvp").event_date == "2026-04-09"
    assert seed.pick_event(events, ["formal"], ["semi"], date(2026, 11, 1), "rsvp").event_date == "2026-11-13"
    assert seed.pick_event(events, ["semi", "formal"], [], date(2026, 11, 1), "rsvp").title == "Semi-formal"
    assert seed.pick_event(events, ["formal"], ["semi"], date(2025, 1, 1), "rsvp") is None


def test_no_personal_column_survives_into_the_headcount_json(world, tmp_path):
    backend, sources = world
    _seed_events(backend, sources)
    forms = {"Redneck RSVP (Responses)": pd.DataFrame({
        "Timestamp": ["2024-09-01 10:00:00", "2024-09-02 10:00:00"],
        "First and Last Name": ["Zelda Quux", "Ignatius Frobnitz"],
        "Will you be coming?": ["duh yes", "maybe"],
        "Notes": ["secret free text", "other free text"],
    })}
    events = pd.DataFrame([{"event_date": "2024-09-12", "title": "Redneck Wedding"}])
    seed.FORM_SPECS.insert(0, {"title": "redneck rsvp", "include": ["redneck"], "exclude": [], "kind": "rsvp"})
    try:
        rows, _ = seed.build_headcounts(forms, events)
    finally:
        seed.FORM_SPECS.pop(0)
    text = json.dumps(rows)
    assert rows[0]["headcount"] == 1  # the maybe is not counted
    for secret in ("Zelda", "Quux", "Ignatius", "Frobnitz", "free text", "@"):
        assert secret not in text
    assert set(rows[0]) == {"form_title", "event_title_match", "event_date", "headcount", "method", "kind"}


def _add_charge(backend, details, amount, day, category):
    rows = [{"transaction_date": day, "amount": amount, "budget_category": category, "purpose": None,
             "details": details, "account": "Wells"}]
    stored = backend.fetch_transactions().to_dict("records")
    assert backend.insert_transactions(split_new_and_duplicate(rows, stored).new, "t2", "t").ok


def test_tier_two_proposes_a_dim_likely_link_and_never_touches_existing_ones(world):
    backend, sources = world
    _seed_events(backend, sources)
    _add_charge(backend, "PURCHASE AUTHORIZED ON 09/03 RAISING CANES", -50.0, "2024-09-03", 5)
    tier1, dropped = seed.infer_links(backend)
    assert dropped.get("date and committee only", 0) >= 1  # tier 1 won't defend it
    backend.record_inferred_links(tier1, seed.ACTOR_LINKS)

    likely, _ = seed.infer_likely_links(backend)
    assert len(likely) == 1
    only = likely[0]
    assert 0.35 <= only["confidence"] <= 0.5 and only["reason"].startswith("Likely: ")
    gbm = int(backend.fetch_events().query("title == 'GBM 2'")["event_id"].iloc[0])
    assert only["event_id"] == gbm

    assert backend.record_inferred_links(likely, seed.ACTOR_LINKS).updated == 1
    again, _ = seed.infer_likely_links(backend)  # linked now, so nothing more to propose
    assert again == []
    before = backend.fetch_event_links().set_index("transaction_id")["event_id"].to_dict()
    backend.record_inferred_links(likely, seed.ACTOR_LINKS)
    assert backend.fetch_event_links().set_index("transaction_id")["event_id"].to_dict() == before


def test_tier_two_skips_ledger_rows_and_ties(world):
    backend, sources = world
    _seed_events(backend, sources)
    backend.record_inferred_links(seed.infer_links(backend)[0], seed.ACTOR_LINKS)  # tier 1 first, as the script does
    _add_charge(backend, "PURCHASE AUTHORIZED ON 09/03 RAISING CANES", -50.0, "2024-09-03", 3)  # Transfers
    assert seed.infer_likely_links(backend)[0] == []
    # a second food event on the same day as GBM 2 ties it: no proposal
    extra = seed.Event(event_date=pd.Timestamp("2024-09-04").date(), title="Coffee Meeting", term_id="FA24",
                       committee_id=5, source="t")
    backend.sync_events([extra.as_row()], "t")
    _add_charge(backend, "PURCHASE AUTHORIZED ON 09/04 RAISING CANES", -20.0, "2024-09-04", 5)
    assert seed.infer_likely_links(backend)[0] == []


def test_fold_moves_retired_lines_adds_budgets_and_is_idempotent(world):
    backend, _ = world
    backend.upsert_budgets("FA24", {5: 1000.0, 8: 300.0, 18: 200.0, 7: 50.0}, "t")
    _add_charge(backend, "PUBLIX", -10.0, "2024-09-01", 8)
    _add_charge(backend, "THE GROVE", -90.0, "2024-09-02", 18)
    with backend._connect() as connection:  # noqa: SLF001
        connection.execute("UPDATE transactions SET purpose = 'Kept note' WHERE details = 'THE GROVE'")
        connection.commit()

    first = seed.fold_retired_lines(backend)
    assert "error" not in first
    assert first["transactions"] == {"8 Meeting Food -> 6": 1, "18 Formal -> 5": 1}
    assert first["budget_rows"] == 2 and first["budgets_added"] == 500.0
    txns = backend.fetch_transactions().set_index("details")
    assert int(txns.loc["PUBLIX", "budget_category"]) == 6 and txns.loc["PUBLIX", "purpose"] == "Meeting Food"
    assert int(txns.loc["THE GROVE", "budget_category"]) == 5 and txns.loc["THE GROVE", "purpose"] == "Kept note"
    with backend._connect() as connection:  # noqa: SLF001
        rows = dict(connection.execute("SELECT committeeid, budget_amount FROM committeebudgets WHERE termid='FA24'").fetchall())
        ids = {r[0] for r in connection.execute("SELECT CommitteeID FROM committees")}
        audits = connection.execute("SELECT COUNT(*) FROM transaction_audit WHERE action = 'fold_retired_lines'").fetchone()[0]
    assert rows == {5: 1200.0, 6: 300.0, 7: 50.0} and not ({8, 12, 13, 14, 15, 16, 18} & ids) and audits == 1

    second = seed.fold_retired_lines(backend)
    assert second["transactions"] == {} and second["budget_rows"] == 0
    with backend._connect() as connection:  # noqa: SLF001
        assert connection.execute("SELECT COUNT(*) FROM transaction_audit WHERE action = 'fold_retired_lines'").fetchone()[0] == 1


def test_link_rules_read_the_retired_line_from_the_purpose_after_the_fold(world):
    backend, sources = world
    _seed_events(backend, sources)
    _add_charge(backend, "PURCHASE AUTHORIZED ON 09/03 RANDOM EATERY", -50.0, "2024-09-03", 8)
    seed.fold_retired_lines(backend)
    # As the seed's ownership step leaves it: GBMs are Operations' (they buy the meeting food).
    gbm = backend.fetch_events().query("title == 'GBM 2'").to_dict("records")[0]
    backend.sync_events([{**{f: gbm.get(f) for f in ("external_key", *backend.EVENT_FIELDS)}, "committee_id": 6}], "t")
    tier1, _ = seed.infer_links(backend)
    eatery = int(backend.fetch_transactions().query("details.str.contains('RANDOM EATERY')", engine="python")["transactionid"].iloc[0])
    assert eatery in {link["transaction_id"] for link in tier1}  # the "Meeting Food" purpose still names a GBM


def test_late_reimbursements_link_by_memo_date_or_to_the_latest_event_before(world):
    backend, sources = world
    _seed_events(backend, sources)  # GBM 2 on Sep 4 and the bar tab on Sep 12, both Membership
    _add_charge(backend, "Reimbursement for GBM pizza 9/4", -30.0, "2024-10-30", 5)
    _add_charge(backend, "ZELLE TO SOMEONE ON 10/31 REF #ABC REIMBURSE", -15.0, "2024-10-31", 5)
    _add_charge(backend, "ZELLE TO SOMEONE ON 03/01 REF #XYZ REIMBURSE", -15.0, "2025-03-01", 5)  # nothing in 100 days
    links, dropped = seed.infer_reimbursement_links(backend)
    titles = backend.fetch_events().set_index("event_id")["title"]
    found = {round(l["confidence"], 1): titles[l["event_id"]] for l in links}
    assert found == {0.8: "GBM 2", 0.4: "Bar Tab at Macdintons"}  # memo date wins; batch -> latest before
    assert dropped == {"no event of that committee in the 100 days before": 1}
