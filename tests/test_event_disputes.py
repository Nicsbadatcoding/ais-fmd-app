"""
Disputed event links and the treasurer's verdicts (council #8, #9).

Synthetic databases only. What must hold:
  * a dispute records its kind and the event it pointed to, and rejects that pair;
  * a rejected pair is never re-created by the rule-based linker;
  * restore / relink / leave each do the right thing to the link and close the flag;
  * "This isn't ours" flags stay as they were;
  * old disputes are recognised on migrate, bulk confirms leave a summary line, and
    an unlink can carry a reason.
"""

from __future__ import annotations

import sqlite3

import pandas as pd

from ais_fmd.data.sqlite_backend import SqliteBackend

MEMBERSHIP = 5
VP = "vp@sandbox.local"
TREASURER = "treasurer@sandbox.local"


def make_db(tmp_path):
    path = tmp_path / "disputes.db"
    backend = SqliteBackend(path)
    with sqlite3.connect(path) as db:
        for key, day, title in (("e1", "2026-09-10", "Zzone Social"), ("e2", "2026-09-12", "Zztwo Brunch")):
            db.execute(
                "INSERT INTO events (external_key, event_date, title, committee_id, source, synced_by) "
                "VALUES (?, ?, ?, ?, 'test', 'test')", (key, day, title, MEMBERSHIP),
            )
        for tag, amount in (("a", -40.0), ("b", -25.5)):
            db.execute(
                "INSERT INTO transactions (transaction_date, details, amount, account, budget_category, natural_key) "
                "VALUES ('2026-09-10', ?, ?, 'Wells Fargo', ?, ?)",
                (f"PURCHASE ZZSHOP{tag}", amount, MEMBERSHIP, f"disp-{tag}"),
            )
    ids = {
        "txn": [int(i) for i in backend.fetch_transactions().sort_values("transactionid")["transactionid"]],
        "event": [int(i) for i in backend.fetch_events().sort_values("event_id")["event_id"]],
    }
    return backend, path, ids


def disputed(tmp_path, *, status="confirmed"):
    backend, path, ids = make_db(tmp_path)
    txn, (e1, e2) = ids["txn"][0], ids["event"]
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO event_links (transaction_id, event_id, linked_by, status) VALUES (?, ?, 'x', ?)",
            (txn, e1, status),
        )
    result = backend.dispute_event_link(txn, (MEMBERSHIP,), "That was for the other event.", VP)
    assert result.updated == 1, result.error
    flag = backend.fetch_flags().iloc[0]
    return backend, path, txn, e1, e2, int(flag["flag_id"])


def links(backend) -> dict[int, tuple[int, str]]:
    frame = backend.fetch_event_links()
    return {int(r["transaction_id"]): (int(r["event_id"]), r["status"]) for _, r in frame.iterrows()}


def test_a_dispute_records_its_kind_event_and_rejection(tmp_path):
    backend, _, txn, e1, _, _ = disputed(tmp_path)
    flag = backend.fetch_flags().iloc[0]
    assert flag["kind"] == "event_link" and int(flag["event_id"]) == e1
    assert flag["status"] == "open" and str(flag["note"]).startswith("Disputed link to ")
    assert txn not in links(backend)
    rejected = backend.load_link_rejections()
    assert [(int(r["transaction_id"]), int(r["event_id"])) for _, r in rejected.iterrows()] == [(txn, e1)]
    assert rejected.iloc[0]["rejected_by"] == VP and "other event" in rejected.iloc[0]["reason"]


def test_a_rejected_pair_is_never_inferred_again_but_another_event_is(tmp_path):
    backend, _, txn, e1, e2, _ = disputed(tmp_path)
    skipped = backend.record_inferred_links([{"transaction_id": txn, "event_id": e1, "confidence": 0.9}], "seed")
    assert (skipped.updated, skipped.unchanged) == (0, 1)
    assert txn not in links(backend)
    other = backend.record_inferred_links([{"transaction_id": txn, "event_id": e2, "confidence": 0.9}], "seed")
    assert other.updated == 1 and links(backend)[txn] == (e2, "inferred")


def test_restore_relinks_confirmed_clears_the_rejection_and_closes_the_flag(tmp_path):
    backend, _, txn, e1, _, flag_id = disputed(tmp_path)
    result = backend.resolve_event_dispute(flag_id, "restore", TREASURER, note="Looks right.")
    assert result.updated == 1, result.error
    assert links(backend)[txn] == (e1, "confirmed")
    assert backend.load_link_rejections().empty
    flag = backend.fetch_flags().iloc[0]
    assert flag["status"] == "resolved" and flag["resolution_note"] == "Looks right."
    assert backend.resolve_event_dispute(flag_id, "restore", TREASURER).unchanged == 1


def test_relink_confirms_the_other_event_and_keeps_the_old_rejection(tmp_path):
    backend, _, txn, e1, e2, flag_id = disputed(tmp_path)
    assert backend.resolve_event_dispute(flag_id, "relink", TREASURER).error  # needs an event
    result = backend.resolve_event_dispute(flag_id, "relink", TREASURER, event_id=e2)
    assert result.updated == 1, result.error
    assert links(backend)[txn] == (e2, "confirmed")
    assert [int(e) for e in backend.load_link_rejections()["event_id"]] == [e1]
    assert backend.fetch_flags().iloc[0]["status"] == "resolved"


def test_leave_keeps_it_unlinked_and_rejected_and_closes_the_flag(tmp_path):
    backend, _, txn, e1, _, flag_id = disputed(tmp_path)
    result = backend.resolve_event_dispute(flag_id, "leave", TREASURER)
    assert result.updated == 1
    assert txn not in links(backend)
    assert [int(e) for e in backend.load_link_rejections()["event_id"]] == [e1]
    flag = backend.fetch_flags().iloc[0]
    assert flag["status"] == "resolved" and flag["resolution_note"]


def test_the_verdict_leaves_the_booking_alone_and_refuses_committee_flags(tmp_path):
    backend, path, ids = make_db(tmp_path)
    txn = ids["txn"][1]
    assert backend.create_flag(txn, (MEMBERSHIP,), "Not our charge, truly.", VP).updated == 1
    flag = backend.fetch_flags().iloc[0]
    assert flag["kind"] == "committee" and pd.isna(flag["event_id"])
    assert backend.resolve_event_dispute(int(flag["flag_id"]), "leave", TREASURER).error
    assert backend.fetch_flags().iloc[0]["status"] == "open"
    assert backend.resolve_event_dispute(999, "leave", TREASURER).error
    assert backend.resolve_event_dispute(int(flag["flag_id"]), "bogus", TREASURER).error
    booked = backend.fetch_transactions().set_index("transactionid").loc[txn, "budget_category"]
    assert int(booked) == MEMBERSHIP


def test_migrate_backfills_old_event_disputes_by_their_note(tmp_path):
    backend, path, ids = make_db(tmp_path)
    with sqlite3.connect(path) as db:
        db.executemany(
            "INSERT INTO transaction_flags (transaction_id, booked_to_committee_id, flagged_by, note) VALUES (?, 5, 'v', ?)",
            [(ids["txn"][0], "Disputed link to Zzone Social (2026-09-10): nope"), (ids["txn"][1], "Not ours")],
        )
        db.execute("UPDATE transaction_flags SET kind = 'committee', event_id = NULL")
    SqliteBackend(path)  # constructing it runs the migration
    frame = backend.fetch_flags().set_index("transaction_id")
    assert frame.loc[ids["txn"][0], "kind"] == "event_link" and pd.isna(frame.loc[ids["txn"][0], "event_id"])
    assert frame.loc[ids["txn"][1], "kind"] == "committee"


def audit_lines(path, **where) -> list[str]:
    with sqlite3.connect(path) as db:
        return [r[0] for r in db.execute(
            "SELECT new_value FROM transaction_audit WHERE action = 'event_link' ORDER BY audit_id"
        )]


def test_confirming_several_links_writes_one_summary_line_and_one_does_not(tmp_path):
    backend, path, ids = make_db(tmp_path)
    e1 = ids["event"][0]
    backend.record_inferred_links(
        [{"transaction_id": t, "event_id": e1, "confidence": 0.7} for t in ids["txn"]], "seed"
    )
    one = backend.confirm_event_links([ids["txn"][0]], None, TREASURER)
    assert one.updated == 1
    assert not any(line.startswith("bulk confirm") for line in audit_lines(path))
    many = backend.confirm_event_links(ids["txn"], None, TREASURER)
    assert many.updated == 1 and many.unchanged == 1
    # One remaining unconfirmed link: a summary is still written for a multi-id call.
    assert [l for l in audit_lines(path) if l.startswith("bulk confirm")] == ["bulk confirm: 1 links, $25.50"]


def test_bulk_confirm_totals_every_link_in_the_call(tmp_path):
    backend, path, ids = make_db(tmp_path)
    backend.record_inferred_links(
        [{"transaction_id": t, "event_id": ids["event"][0], "confidence": 0.7} for t in ids["txn"]], "seed"
    )
    assert backend.confirm_event_links(ids["txn"], None, TREASURER).updated == 2
    assert [l for l in audit_lines(path) if l.startswith("bulk confirm")] == ["bulk confirm: 2 links, $65.50"]


def test_an_unlink_reason_reaches_the_audit_and_the_history(tmp_path):
    backend, path, ids = make_db(tmp_path)
    txn, e1 = ids["txn"][0], ids["event"][0]
    backend.link_transactions_to_events([(txn, e1)], TREASURER)
    assert backend.unlink_transaction_from_event(txn, TREASURER, "Wrong night").updated == 1
    history = backend.load_link_history(txn)
    assert list(history.columns) == ["changed_at", "actor", "field", "old_value", "new_value"]
    assert len(history) == 2 and history.iloc[0]["new_value"] == "unlinked: Wrong night"
    # The old two-argument call still works.
    backend.link_transactions_to_events([(txn, e1)], TREASURER)
    assert backend.unlink_transaction_from_event(txn, TREASURER).updated == 1


# --- The treasurer's page ------------------------------------------------------------

from streamlit.testing.v1 import AppTest  # noqa: E402

from ais_fmd import auth  # noqa: E402
from tests.test_event_charges_view import MEMBERSHIP as VIEW_MEMBERSHIP, _ids, _link, charges_db  # noqa: E402,F401
from tests.test_views import ROOT, TIMEOUT, assert_clean, seeded_db, use_db  # noqa: E402,F401


def _queue() -> AppTest:
    app = AppTest.from_file(str(ROOT / "ais_fmd" / "views" / "ReviewQueue.py"), default_timeout=TIMEOUT)
    app.session_state[auth.SESSION_KEY] = auth.Identity(
        email="t@sandbox.local", role=auth.Role.TREASURER, committee_id=None
    )
    return app.run()


def _dispute_a(path):
    a = _ids(path)["a"]
    backend = SqliteBackend(path)
    assert backend.dispute_event_link(a, (VIEW_MEMBERSHIP,), "That was the Tuesday meeting snacks.", VP).updated == 1
    return a


def test_the_queue_shows_an_event_dispute_as_its_own_card_and_restore_closes_it(charges_db):
    a = _dispute_a(charges_db)
    app = _queue()
    assert_clean(app, "queue with a disputed link")
    text = "\n".join(str(e.value) for e in [*app.markdown, *app.caption])
    assert "Disputed event link" in text and "Tuesday meeting snacks" in text and "Zzmembership Social" in text
    assert "Move it to" not in " ".join(str(w.label) for w in [*app.selectbox])
    flag_id = int(SqliteBackend(charges_db).fetch_flags().iloc[0]["flag_id"])
    next(b for b in app.button if b.key == f"dispute_restore_{flag_id}").click().run()
    assert_clean(app, "restore")
    assert _link(charges_db, "a")[0] == "m-1" and _link(charges_db, "a")[1] == "confirmed"
    assert SqliteBackend(charges_db).fetch_flags().iloc[0]["status"] == "resolved"
    assert SqliteBackend(charges_db).load_link_rejections().empty
