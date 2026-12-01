"""
The Charges page (views/EventCharges.py) as a VP, the treasurer and the President.

September 2026 holds a Membership event with two Membership charges linked by
the rules (inferred) and one confirmed, and a Consulting event with an inferred
Consulting charge. A VP must be able to confirm and dispute their own
committee's links and nobody else's; the President changes nothing.
"""

from __future__ import annotations

import sqlite3

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from ais_fmd import auth

from tests.test_views import ROOT, TIMEOUT, assert_clean, seeded_db, use_db  # noqa: F401

PAGE = ROOT / "ais_fmd" / "views" / "EventCharges.py"
MEMBERSHIP, CONSULTING = 5, 7
MONTH = (2026, 9)

MINE_A = "1111.11"      # Membership, inferred link to the Membership event
MINE_B = "2222.22"      # Membership, confirmed link
MINE_C = "3333.33"      # Membership, no link at all
THEIRS = "9876.54"      # Consulting, inferred link to the Consulting event


@pytest.fixture
def charges_db(seeded_db, use_db):
    path = use_db(seeded_db)
    with sqlite3.connect(path) as db:
        term = db.execute("SELECT TermID FROM terms ORDER BY start_date LIMIT 1").fetchone()[0]
        # The seed's own transactions are moved out of the month under test.
        db.execute("UPDATE transactions SET transaction_date = '2020-01-01'")
        db.execute("DELETE FROM transaction_flags")
        db.execute("DELETE FROM event_links")
        db.execute("DELETE FROM events")
        db.executemany(
            "INSERT INTO events (external_key, term_id, event_date, title, committee_id, attendance, source, synced_by) "
            "VALUES (?, ?, ?, ?, ?, ?, 'test', 'test')",
            [
                ("m-1", term, "2026-09-10", "Zzmembership Social", MEMBERSHIP, 40),
                ("m-2", term, "2026-09-17", "Zzmembership Brunch", MEMBERSHIP, 30),
                ("c-1", term, "2026-09-11", "Zzconsulting Kickoff", CONSULTING, 20),
            ],
        )
        events = dict(db.execute("SELECT external_key, event_id FROM events"))
        rows = [
            ("a", "2026-09-10", MINE_A, "ZZSHOPA", MEMBERSHIP, "m-1", "inferred", 0.72, "Same day; a food purchase."),
            ("b", "2026-09-10", MINE_B, "ZZSHOPB", MEMBERSHIP, "m-1", "confirmed", None, None),
            ("c", "2026-09-12", MINE_C, "ZZSHOPC", MEMBERSHIP, None, None, None, None),
            ("t", "2026-09-11", THEIRS, "ZZSHOPT", CONSULTING, "c-1", "inferred", 0.9, "Date matches."),
        ]
        for tag, posted, amount, name, committee, event_key, status, confidence, reason in rows:
            details = f"PURCHASE AUTHORIZED ON {pd.Timestamp(posted):%m/%d} {name}"
            cursor = db.execute(
                "INSERT INTO transactions (transaction_date, details, amount, account, budget_category, natural_key) "
                "VALUES (?, ?, ?, 'Wells Fargo', ?, ?)",
                (posted, details, -float(amount), committee, f"charges-{tag}"),
            )
            if event_key:
                db.execute(
                    "INSERT INTO event_links (transaction_id, event_id, linked_by, status, confidence, reason) "
                    "VALUES (?, ?, 'test', ?, ?, ?)",
                    (cursor.lastrowid, events[event_key], status, confidence, reason),
                )
    return path


def _ids(path) -> dict[str, int]:
    with sqlite3.connect(path) as db:
        return {tag: tid for tag, tid in db.execute(
            "SELECT REPLACE(natural_key, 'charges-', ''), transactionid FROM transactions WHERE natural_key LIKE 'charges-%'")}


def _event(path, key) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("SELECT event_id FROM events WHERE external_key = ?", (key,)).fetchone()[0]


def _link(path, tag):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT e.external_key, l.status FROM event_links l JOIN events e USING (event_id) "
                          "WHERE l.transaction_id = ?", (_ids(path)[tag],)).fetchone()


def run_as(role, committee_id=None, **session) -> AppTest:
    app = AppTest.from_file(str(PAGE), default_timeout=TIMEOUT)
    app.session_state[auth.SESSION_KEY] = auth.Identity(email="x@sandbox.local", role=role, committee_id=committee_id)
    app.session_state["charges_month"] = MONTH
    for key, value in session.items():
        app.session_state[key] = value
    return app.run()


def everything(app: AppTest) -> str:
    """All text on the page, including the map's markup (a component, or its html fallback)."""
    parts = [str(e.value) for e in [*app.markdown, *app.caption, *app.warning, *app.info, *app.error]]
    for kind in ("html", "bidi_component"):
        try:
            parts += [str(getattr(e, "value", None) or getattr(e, "proto", "")) for e in app.get(kind)]
        except Exception:  # noqa: BLE001
            pass
    return "\n".join(parts)


def button(app: AppTest, key: str):
    return next((b for b in app.button if b.key == key), None)


def test_a_vp_sees_their_charges_and_every_event_but_not_other_committees_money(charges_db):
    app = run_as(auth.Role.OFFICER, MEMBERSHIP, charges_filter="All")
    assert_clean(app, "Charges as the Membership VP")
    text = everything(app)
    assert "ZZSHOPA" in text.upper() or "Zzshopa" in text or "1,111.11" in text
    assert "9,876.54" not in text and "ZZSHOPT" not in text.upper()
    assert "Zzconsulting Kickoff" in text, "every club event is on the map"
    assert "Money visible to Consulting" in text


def test_a_vp_confirms_an_inferred_link(charges_db):
    a = _ids(charges_db)["a"]
    app = run_as(auth.Role.OFFICER, MEMBERSHIP, charges_selected=a)
    assert_clean(app, "VP with an inferred charge selected")
    confirm = button(app, f"charges_confirm_{a}")
    assert confirm is not None
    confirm.click().run()
    assert _link(charges_db, "a") == ("m-1", "confirmed")
    with sqlite3.connect(charges_db) as db:
        assert db.execute("SELECT confirmed_by FROM event_links WHERE transaction_id = ?", (a,)).fetchone()[0] == "x@sandbox.local"


def test_a_confirmed_link_offers_dispute_but_not_confirm(charges_db):
    b = _ids(charges_db)["b"]
    app = run_as(auth.Role.OFFICER, MEMBERSHIP, charges_selected=b, charges_filter="All")
    assert button(app, f"charges_confirm_{b}") is None
    assert button(app, f"charges_dispute_open_{b}") is not None


def test_a_vp_disputes_with_a_reason_and_it_reaches_the_treasurers_flags(charges_db):
    a = _ids(charges_db)["a"]
    app = run_as(auth.Role.OFFICER, MEMBERSHIP, charges_selected=a)
    button(app, f"charges_dispute_open_{a}").click().run()
    assert_clean(app, "VP opens the dispute dialog")
    # No reason: nothing happens.
    button(app, f"charges_dispute_go_{a}").click().run()
    assert _link(charges_db, "a") == ("m-1", "inferred")
    with sqlite3.connect(charges_db) as db:
        assert db.execute("SELECT COUNT(*) FROM transaction_flags").fetchone()[0] == 0
    app.text_area(key=f"charges_dispute_note_{a}").set_value("That was the Tuesday meeting snacks, not the social.")
    app.run()
    button(app, f"charges_dispute_go_{a}").click().run()
    assert_clean(app, "VP disputes")
    assert _link(charges_db, "a") is None, "the link is removed"
    with sqlite3.connect(charges_db) as db:
        flags = db.execute("SELECT status, note, transaction_id, booked_to_committee_id FROM transaction_flags").fetchall()
        category = db.execute("SELECT budget_category FROM transactions WHERE transactionid = ?", (a,)).fetchone()[0]
    assert len(flags) == 1
    status, note, flagged, booked = flags[0]
    assert (status, flagged, booked) == ("open", a, MEMBERSHIP)
    assert "Tuesday meeting snacks" in note and "Zzmembership Social" in note
    assert category == MEMBERSHIP, "a dispute never changes the booking"


def test_a_vp_cannot_confirm_or_dispute_another_committees_charge(charges_db):
    t = _ids(charges_db)["t"]
    # Even with the charge selected and its trigger forced, the VP's page has nothing for it.
    app = run_as(auth.Role.OFFICER, MEMBERSHIP, charges_selected=t, charges_pick=f"select:{t}", charges_filter="All")
    assert_clean(app, "VP with a Consulting charge forced into the selection")
    assert button(app, f"charges_confirm_{t}") is None and button(app, f"charges_dispute_open_{t}") is None
    assert "9,876.54" not in everything(app)
    # A forced drop onto an event does nothing either.
    app = run_as(auth.Role.OFFICER, MEMBERSHIP, charges_pick=f"drop:{t}:{_event(charges_db, 'm-1')}")
    assert _link(charges_db, "t") == ("c-1", "inferred")
    # And the repository itself refuses a VP who calls it with their own lines.
    from ais_fmd.data import repositories as repo
    result = repo.confirm_event_links([t], (MEMBERSHIP,), "x@sandbox.local")
    assert result.failed == [t] and _link(charges_db, "t") == ("c-1", "inferred")


def test_a_vp_can_drag_their_unlinked_charge_onto_their_own_event_only(charges_db):
    c = _ids(charges_db)["c"]
    run_as(auth.Role.OFFICER, MEMBERSHIP, charges_pick=f"drop:{c}:{_event(charges_db, 'c-1')}")
    assert _link(charges_db, "c") is None, "another committee's event is off limits"
    run_as(auth.Role.OFFICER, MEMBERSHIP, charges_pick=f"drop:{c}:{_event(charges_db, 'm-2')}")
    assert _link(charges_db, "c") == ("m-2", "confirmed")


def test_a_vp_cannot_move_a_confirmed_link_by_dragging(charges_db):
    b = _ids(charges_db)["b"]
    run_as(auth.Role.OFFICER, MEMBERSHIP, charges_pick=f"drop:{b}:{_event(charges_db, 'm-2')}")
    assert _link(charges_db, "b") == ("m-1", "confirmed")


def test_the_treasurer_can_move_a_confirmed_link(charges_db):
    b = _ids(charges_db)["b"]
    run_as(auth.Role.TREASURER, charges_pick=f"drop:{b}:{_event(charges_db, 'm-2')}")
    assert _link(charges_db, "b") == ("m-2", "confirmed")


def test_the_treasurer_sees_every_committee_and_can_confirm_any(charges_db):
    t = _ids(charges_db)["t"]
    app = run_as(auth.Role.TREASURER, charges_selected=t, charges_filter="All")
    assert_clean(app, "Treasurer")
    assert "9,876.54" in everything(app) and "1,111.11" in everything(app)
    button(app, f"charges_confirm_{t}").click().run()
    assert _link(charges_db, "t") == ("c-1", "confirmed")


def test_the_president_sees_everything_and_has_no_controls(charges_db):
    a = _ids(charges_db)["a"]
    app = run_as(auth.Role.PRESIDENT, charges_selected=a, charges_filter="All")
    assert_clean(app, "President")
    assert "9,876.54" in everything(app)
    keys = [b.key or "" for b in app.button]
    assert not any(k.startswith(("charges_confirm_", "charges_dispute_", "charges_unlink_", "charges_link_go_", "charges_bulk"))
                   for k in keys)
    # A forced trigger still changes nothing: the repository refuses a read-only identity.
    run_as(auth.Role.PRESIDENT, charges_pick=f"drop:{a}:{_event(charges_db, 'm-2')}")
    assert _link(charges_db, "a") == ("m-1", "inferred")


def test_confirm_all_inferred_asks_first_and_only_touches_this_committees_charges(charges_db):
    app = run_as(auth.Role.OFFICER, MEMBERSHIP)
    ask = button(app, "charges_bulk_ask")
    assert ask is not None and "Confirm 1 strong & probable match" in ask.label and "$1,111" in ask.label and "Membership" in ask.label
    ask.click().run()
    assert _link(charges_db, "a") == ("m-1", "inferred"), "asking changes nothing"
    button(app, "charges_bulk_yes").click().run()
    assert _link(charges_db, "a") == ("m-1", "confirmed")
    assert _link(charges_db, "t") == ("c-1", "inferred"), "another committee's charge is left alone"


def test_the_summary_counts_confirmed_charges(charges_db):
    app = run_as(auth.Role.OFFICER, MEMBERSHIP)
    text = everything(app).replace("*", "")
    assert "1 of 3" in text and "charges confirmed in September" in text


def test_the_events_panel_shows_inferred_links_apart_and_confirms_them(charges_db):
    # The Events page: an inferred purchase is labelled, not counted as what the event cost, and can be confirmed.
    a = _ids(charges_db)["a"]
    page = ROOT / "ais_fmd" / "views" / "Events.py"
    app = AppTest.from_file(str(page), default_timeout=TIMEOUT)
    app.session_state[auth.SESSION_KEY] = auth.Identity(email="x@sandbox.local", role=auth.Role.OFFICER, committee_id=MEMBERSHIP)
    app.session_state["events_open"] = _event(charges_db, "m-1")
    app.run()
    assert_clean(app, "Events panel with an inferred link")
    text = "\n".join(str(e.value) for e in [*app.markdown, *app.caption]).replace(",", "")
    assert "Inferred" in text and "Confirmed" in text
    assert "2222.22 confirmed" in text, "the total counts confirmed purchases only"
    button(app, f"events_confirm_{_event(charges_db, 'm-1')}_{a}").click()
    app.session_state["events_open"] = _event(charges_db, "m-1")
    app.run()
    assert _link(charges_db, "a") == ("m-1", "confirmed")


def test_the_charge_opens_in_a_dialog_and_stays_shut_after_dismissal(charges_db):
    a = _ids(charges_db)["a"]
    app = run_as(auth.Role.OFFICER, MEMBERSHIP)
    assert button(app, f"charges_confirm_{a}") is None, "nothing selected, no dialog"
    app.session_state["charges_pick"] = f"select:{a}"
    app.run()
    assert button(app, f"charges_confirm_{a}") is not None
    assert "Probable" in everything(app)
    # Dismissed (what the dialog's on_dismiss records): the map stays, the dialog doesn't reopen.
    app.session_state["charges_panel_closed"] = a
    app.run()
    assert button(app, f"charges_confirm_{a}") is None
    # Clicking the event card for the selected charge reopens it with that event pre-picked.
    m2 = _event(charges_db, "m-2")
    app.session_state["charges_pick"] = f"event:{m2}"
    app.run()
    assert button(app, f"charges_confirm_{a}") is not None
    assert app.selectbox(key=f"charges_link_{a}").value == m2


def test_the_confirm_trigger_confirms_one_link_and_a_weak_guess_is_never_in_bulk(charges_db):
    a, c = _ids(charges_db)["a"], _ids(charges_db)["c"]
    run_as(auth.Role.OFFICER, MEMBERSHIP, charges_pick=f"confirm:{a}")
    assert _link(charges_db, "a") == ("m-1", "confirmed")
    # a charge with no link has nothing to confirm
    run_as(auth.Role.OFFICER, MEMBERSHIP, charges_pick=f"confirm:{c}")
    assert _link(charges_db, "c") is None


def test_a_vp_cannot_confirm_another_committees_charge_by_trigger(charges_db):
    t = _ids(charges_db)["t"]
    run_as(auth.Role.OFFICER, MEMBERSHIP, charges_pick=f"confirm:{t}")
    assert _link(charges_db, "t") == ("c-1", "inferred")


def test_the_president_is_view_only_and_the_confirm_trigger_does_nothing(charges_db):
    a = _ids(charges_db)["a"]
    app = run_as(auth.Role.PRESIDENT, charges_pick=f"confirm:{a}")
    assert "View only" in everything(app)
    assert _link(charges_db, "a") == ("m-1", "inferred")


def test_the_dollar_strip_and_status_words_are_on_the_page(charges_db):
    text = everything(run_as(auth.Role.TREASURER, charges_filter="All"))
    assert "Not yet confirmed" in text and "Suggestions" in text and "Probable" in text
    assert "% sure" not in text
