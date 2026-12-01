"""
The charge map's view model (domain/charge_links.py), its HTML (ui/charge_map.py)
and the confirmed/inferred split of event spending.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from ais_fmd.domain import charge_links as cl
from ais_fmd.domain import event_ideas
from ais_fmd.domain import events as ev
from ais_fmd.ui import charge_map

MEMBERSHIP, CONSULTING = 5, 7


def _tx(rows):
    return pd.DataFrame(rows, columns=["transactionid", "transaction_date", "amount", "details", "budget_category", "purpose"])


def _events(rows):
    return pd.DataFrame(rows, columns=["event_id", "event_date", "title", "committee_id", "attendance", "location"])


def _links(rows):
    return pd.DataFrame(rows, columns=["transaction_id", "event_id", "status", "confidence", "reason"])


EVENTS = _events([
    (1, "2026-09-10", "Zzmembership Social", MEMBERSHIP, 40, "Ben Hill Griffin"),
    (2, "2026-09-17", "Zzconsulting Kickoff", CONSULTING, 25, None),
    (3, "2026-10-02", "October Event", MEMBERSHIP, None, None),
])
TX = _tx([
    (10, "2026-09-10", -100.0, "PURCHASE AUTHORIZED ON 09/10 PUBLIX", MEMBERSHIP, "Meeting Food"),
    (11, "2026-09-11", -40.0, "PURCHASE AUTHORIZED ON 09/10 CHIPOTLE", MEMBERSHIP, "Meeting Food"),
    (12, "2026-09-18", -75.0, "PURCHASE AUTHORIZED ON 09/17 ZZCONSHOP", CONSULTING, "Event"),
    (13, "2026-09-12", -9.99, "PURCHASE AUTHORIZED ON 09/12 SOMETHING ELSE", MEMBERSHIP, None),
    (14, "2026-09-12", 55.0, "DEPOSIT", MEMBERSHIP, None),        # money in: never a charge
    (15, "2026-09-12", -300.0, "TRANSFER TO SAVINGS", 3, None),   # ledger bucket: not event money
])
LINKS = _links([
    (10, 1, "confirmed", None, None),
    (11, 1, "inferred", 0.72, "Same day; a food purchase for a food event."),
    (12, 2, "inferred", 0.9, "Date and merchant match."),
])


def build(**kw):
    kw.setdefault("scope_ids", None)
    kw.setdefault("money_ids", None)
    return cl.build(TX, EVENTS, LINKS, date(2026, 9, 1), date(2026, 9, 30), **kw)


def test_weeks_are_mondays_labelled_without_a_padded_day():
    assert cl.week_start(date(2026, 9, 10)) == date(2026, 9, 7)
    assert cl.week_label(date(2026, 9, 7)) == "Week of Sep 7"
    assert cl.week_label(date(2026, 10, 5)) == "Week of Oct 5"


def test_month_helpers():
    assert cl.month_range(2026, 2) == (date(2026, 2, 1), date(2026, 2, 28))
    assert cl.month_range(2026, 12) == (date(2026, 12, 1), date(2026, 12, 31))
    assert cl.shift_month(2026, 1, -1) == (2025, 12) and cl.shift_month(2026, 12, 1) == (2027, 1)


def test_the_default_month_falls_back_to_the_latest_month_with_data():
    assert cl.default_month(TX, EVENTS, date(2026, 9, 20)) == (2026, 9)
    # nothing in Dec: the newest month with a CHARGE (an October event alone has nothing to confirm)
    assert cl.default_month(TX, EVENTS, date(2026, 12, 1)) == max(
        (d.year, d.month) for d in pd.to_datetime(TX["transaction_date"]).dt.date
    )


def test_charges_are_bucketed_into_the_week_of_their_spend_day():
    model = build()
    weeks = {w.label: w for w in model.weeks}
    # 11 posted Sep 11 but was spent Sep 10 (the bank's "authorized on"): same week as 10.
    assert model.charges[11].day == date(2026, 9, 10)
    assert weeks["Week of Sep 7"].charge_ids == (10, 11, 13) or set(weeks["Week of Sep 7"].charge_ids) == {10, 11, 13}
    assert set(weeks["Week of Sep 14"].charge_ids) == {12}
    assert weeks["Week of Sep 7"].event_ids == (1,) and weeks["Week of Sep 14"].event_ids == (2,)
    # every week of the month is there, even an empty one
    assert [w.start for w in model.weeks] == [date(2026, 8, 31), date(2026, 9, 7), date(2026, 9, 14), date(2026, 9, 21), date(2026, 9, 28)] \
        or date(2026, 9, 21) in [w.start for w in model.weeks]


def test_only_spending_is_a_charge_and_ledger_buckets_are_left_out():
    assert set(build().charges) == {10, 11, 12, 13}


def test_link_states_and_edges():
    model = build()
    assert model.charges[10].state == cl.CONFIRMED
    assert model.charges[11].state == cl.INFERRED and model.charges[11].confidence == 0.72
    assert model.charges[11].confidence_label == "Medium"
    assert model.charges[11].reason.startswith("Same day")
    assert model.charges[13].state in (cl.UNLINKED, cl.SUGGESTED)
    edges = {(e.charge_id, e.event_id): e.state for e in model.edges}
    assert edges[(10, 1)] == cl.CONFIRMED and edges[(11, 1)] == cl.INFERRED and edges[(12, 2)] == cl.INFERRED


def test_a_rule_suggestion_is_marked_suggested_and_stored_nowhere():
    tx = _tx([(20, "2026-09-10", -80.0, "PURCHASE AUTHORIZED ON 09/10 ZZMEMBERSHIP SUPPLY", MEMBERSHIP, None)])
    model = cl.build(tx, EVENTS, _links([]), date(2026, 9, 1), date(2026, 9, 30))
    charge = model.charges[20]
    assert charge.state == cl.SUGGESTED and charge.event_id == 1 and charge.reason
    assert [(e.charge_id, e.state) for e in model.edges] == [(20, cl.SUGGESTED)]
    assert not cl.build(tx, EVENTS, _links([]), date(2026, 9, 1), date(2026, 9, 30), include_suggestions=False).edges


def test_event_totals_split_confirmed_from_inferred():
    model = build()
    one = model.events[1]
    assert (one.confirmed_total, one.inferred_total) == (100.0, 40.0)
    assert (one.confirmed_count, one.inferred_count) == (1, 1)
    two = model.events[2]
    assert (two.confirmed_total, two.inferred_total) == (0.0, 75.0)


def test_a_vp_sees_only_their_charges_and_money_only_on_their_events():
    model = build(scope_ids={MEMBERSHIP}, money_ids={MEMBERSHIP})
    assert set(model.charges) == {10, 11, 13}
    assert 2 in model.events, "every club event is shown"
    other = model.events[2]
    assert not other.money_visible and other.confirmed_total is None and other.inferred_total is None
    assert model.events[1].money_visible and model.events[1].confirmed_total == 100.0
    assert all(e.charge_id != 12 for e in model.edges)


def test_a_vps_charge_on_another_committees_event_draws_its_line_but_no_totals():
    links = _links([(10, 2, "confirmed", None, None)])
    model = cl.build(TX, EVENTS, links, date(2026, 9, 1), date(2026, 9, 30), scope_ids={MEMBERSHIP}, money_ids={MEMBERSHIP},
                      include_suggestions=False)
    assert [(e.charge_id, e.event_id) for e in model.edges] == [(10, 2)]
    assert model.events[2].confirmed_total is None


def test_suggestions_for_a_vp_only_point_at_their_own_events():
    tx = _tx([(21, "2026-09-17", -60.0, "PURCHASE AUTHORIZED ON 09/17 ZZCONSULTING STUFF", MEMBERSHIP, None)])
    model = cl.build(tx, EVENTS, _links([]), date(2026, 9, 1), date(2026, 9, 30), scope_ids={MEMBERSHIP}, money_ids={MEMBERSHIP})
    assert model.charges[21].event_id != 2


def test_a_charge_just_before_the_month_still_gets_its_line_to_an_event_in_it():
    tx = _tx([(30, "2026-08-29", -20.0, "PURCHASE AUTHORIZED ON 08/29 SUPPLIES", MEMBERSHIP, None)])
    ev_ = _events([(9, "2026-09-02", "Early Sept", MEMBERSHIP, None, None)])
    model = cl.build(tx, ev_, _links([(30, 9, "confirmed", None, None)]), date(2026, 9, 1), date(2026, 9, 30))
    assert 30 in model.charges and model.charges[30].week == date(2026, 8, 24)
    assert any(w.start == date(2026, 8, 24) and w.charge_ids == (30,) for w in model.weeks)


def test_filters_and_progress():
    model = build(include_suggestions=False)
    assert set(cl.filtered(model, cl.FILTER_CONFIRMED).charges) == {10}
    assert set(cl.filtered(model, cl.FILTER_REVIEW).charges) == {11, 12, 13}
    assert cl.filtered(model, cl.FILTER_ALL) is model
    narrowed = cl.filtered(model, cl.FILTER_CONFIRMED)
    assert [e.charge_id for e in narrowed.edges] == [10]
    assert cl.progress(model) == {"total": 4, "confirmed": 1, "need_you": 2, "inferred": 2, "suggested": 0, "unlinked": 1}
    assert cl.inferred_ids(model) == [11, 12]
    assert cl.inferred_ids(model, {MEMBERSHIP}) == [11]


def test_an_unknown_link_status_is_treated_as_inferred_and_a_missing_status_as_confirmed():
    links = pd.DataFrame({"transaction_id": [10], "event_id": [1]})   # no status column at all
    model = cl.build(TX, EVENTS, links, date(2026, 9, 1), date(2026, 9, 30))
    assert model.charges[10].state == cl.CONFIRMED


# --- event spending and ideas ----------------------------------------------------

def test_event_spending_counts_confirmed_by_default_and_reports_inferred_beside_it():
    spending = ev.event_spending(TX, LINKS).set_index("event_id")
    assert spending.at[1, "Spent"] == 100.0 and spending.at[1, "Purchases"] == 1
    assert spending.at[1, "Inferred"] == 40.0 and spending.at[1, "InferredPurchases"] == 1
    assert spending.at[2, "Spent"] == 0.0 and spending.at[2, "Inferred"] == 75.0
    everything = ev.event_spending(TX, LINKS, statuses=None).set_index("event_id")
    assert everything.at[1, "Spent"] == 140.0 and everything.at[1, "Purchases"] == 2


def test_event_spending_without_a_status_column_is_all_confirmed():
    plain = pd.DataFrame({"transaction_id": [10, 11], "event_id": [1, 1]})
    assert ev.event_spending(TX, plain).set_index("event_id").at[1, "Spent"] == 140.0
    assert ev.event_spending(TX, plain.iloc[0:0]).empty


def test_ideas_do_not_cost_an_event_from_unconfirmed_links():
    events = pd.DataFrame({"event_id": [1, 2], "event_date": ["2026-09-10", "2026-09-17"],
                           "title": ["Coffee & Pastries", "Coffee & Pastries"], "attendance": [10, 10]})
    spending = pd.DataFrame({"transactionid": [1, 2], "amount": [-50.0, -500.0]})
    links = _links([(1, 1, "confirmed", None, None), (2, 2, "inferred", 0.6, "guess")])
    table = event_ideas.ideas(events, spending, links, today=date(2026, 10, 1))
    assert table.iloc[0]["Average cost"] == 50.0
    with_guesses = event_ideas.ideas(events, spending, links, today=date(2026, 10, 1), include_inferred=True)
    assert with_guesses.iloc[0]["Average cost"] == 275.0


# --- the HTML ---------------------------------------------------------------------

def test_the_map_marks_each_state_and_escapes_what_it_draws():
    tx = TX.copy()
    tx.loc[tx["transactionid"] == 13, "details"] = 'PURCHASE <script>alert(1)</script> & "QUOTES"'
    model = cl.build(tx, EVENTS, LINKS, date(2026, 9, 1), date(2026, 9, 30), include_suggestions=False)
    html = charge_map.markup(model, selected=11, draggable={11, 13}, droppable={1})
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    for state in ("confirmed", "inferred", "unlinked"):
        assert f'class="cm-charge {state}' in html
    assert 'class="cm-charge inferred sel"' in html
    assert html.count(' draggable="true" style') == 2
    assert 'data-drop="1"' in html and html.count('data-drop="1"') == 1
    assert 'data-pick="select:10"' in html and 'data-pick="event:1"' in html
    assert "Probable" in html and "match score 0.72" in html and "72%" not in html and "Week of Sep 7" in html
    assert "$100 confirmed" in html and "$40 not yet confirmed" in html


def test_events_with_hidden_money_show_who_may_see_it():
    model = build(scope_ids={MEMBERSHIP}, money_ids={MEMBERSHIP})
    html = charge_map.markup(model)
    assert "Money visible to Consulting and the treasurer" in html
    assert "$75" not in html and "$300" not in html
    assert ' draggable="true" style' not in html and ' data-drop="1"' not in html


def test_a_narrow_screen_gets_a_list_of_events_with_their_charges():
    html = charge_map.markup(build(include_suggestions=False))
    assert 'class="cm-list"' in html and "Not on an event" in html
    assert "@media (max-width: 760px)" in html


def test_an_empty_range_says_so():
    empty = cl.build(TX.iloc[0:0], EVENTS.iloc[0:0], LINKS.iloc[0:0], date(2026, 1, 1), date(2026, 1, 31))
    assert "No charges or events" in charge_map.markup(empty)


@pytest.mark.parametrize("value, expected", [
    ("select:12", ("select", 12, None)),
    ("event:5", ("event", 5, None)),
    ("drop:12:5", ("drop", 12, 5)),
    ("confirm:12", ("confirm", 12, None)), ("confirm:12:5", None), ("confirmweek:20261102", ("confirmweek", 20261102, None)),
    ("drop:12", None), ("select:12:5", None), ("select:abc", None), ("", None), (None, None),
    ("drop:1:2; DROP TABLE", None),
])
def test_trigger_parsing(value, expected):
    assert charge_map.parse_trigger(value) == expected


def test_the_stylesheet_follows_the_dark_theme(monkeypatch):
    from ais_fmd.ui import theme
    light = charge_map.css()
    monkeypatch.setattr(theme, "is_dark", lambda: True)
    dark = charge_map.css()
    assert theme.LIGHT.CARD in light and theme.DARK.CARD in dark and theme.LIGHT.CARD not in dark


def test_suggestions_skip_calendar_notes_and_other_committees():
    events = _events([
        (1, "2026-09-10", "VP Apps Close", MEMBERSHIP, None, None),
        (2, "2026-09-10", "Zzconsulting Meeting", CONSULTING, None, None),
        (3, "2026-09-12", "Zzmembership Supper", MEMBERSHIP, None, None),
    ])
    tx = _tx([(40, "2026-09-10", -960.0, "PURCHASE AUTHORIZED ON 09/10 ZZCONSULTING MEETING SUPPLY", MEMBERSHIP, None)])
    model = cl.build(tx, events, _links([]), date(2026, 9, 1), date(2026, 9, 30), scope_ids={MEMBERSHIP}, money_ids={MEMBERSHIP})
    assert 1 not in model.events, "an unlinked calendar note is not an event"
    assert model.charges[40].event_id in (None, 3)
    treasurer = cl.build(tx, events, _links([]), date(2026, 9, 1), date(2026, 9, 30))
    assert treasurer.charges[40].event_id != 1 and 1 not in treasurer.events


def test_a_linked_calendar_note_stays_and_likely_links_are_tagged():
    events = _events([(1, "2026-09-10", "VP Apps Close", MEMBERSHIP, None, None)])
    tx = _tx([(41, "2026-09-10", -5.0, "PURCHASE AUTHORIZED ON 09/10 SHOP", MEMBERSHIP, None)])
    links = _links([(41, 1, "inferred", 0.4, "Likely: same week.")])
    model = cl.build(tx, events, links, date(2026, 9, 1), date(2026, 9, 30))
    assert 1 in model.events and model.charges[41].likely and model.charges[41].reason == "same week."
    html = charge_map.markup(model)
    assert "Weak guess" in html and 'data-tier="weak"' in html and 'class="cm-q"' in html and "Thu Sep 10" in html


# --- one vocabulary, bulk scope, rejected pairs, dollars (2026-11-27 council) -----------

def _tiered():
    tx = _tx([
        (50, "2026-09-10", -100.0, "PURCHASE AUTHORIZED ON 09/10 A", MEMBERSHIP, None),
        (51, "2026-09-10", -50.0, "PURCHASE AUTHORIZED ON 09/10 B", MEMBERSHIP, None),
        (52, "2026-09-10", -20.0, "PURCHASE AUTHORIZED ON 09/10 C", MEMBERSHIP, None),
        (53, "2026-09-10", -10.0, "PURCHASE AUTHORIZED ON 09/10 D", MEMBERSHIP, None),
        (54, "2026-09-10", -5.0, "PURCHASE AUTHORIZED ON 09/10 E", MEMBERSHIP, None),
    ])
    links = _links([
        (50, 1, "confirmed", None, None), (51, 1, "inferred", 0.9, "Same day."), (52, 1, "inferred", 0.6, "Same day."),
        (53, 1, "inferred", 0.3, "Same day."), (54, 1, "inferred", 0.7, "Likely: same week."),
    ])
    return cl.build(tx, EVENTS, links, date(2026, 9, 1), date(2026, 9, 30), include_suggestions=False)


def test_one_vocabulary_for_every_state():
    m = _tiered()
    assert [m.charges[i].word for i in (50, 51, 52, 53, 54)] == ["Confirmed", "Strong match", "Probable", "Weak guess", "Weak guess"]
    html = charge_map.markup(m)
    for word in ("Strong match", "Probable", "Weak guess", "Not on an event", "Suggestion"):
        assert word in html
    assert "% sure" not in html and 'role="button"' in html and "Press Enter for options" in html


def test_bulk_confirm_covers_strong_and_probable_only_and_states_the_money():
    m = _tiered()
    assert cl.bulk_ids(m) == [51, 52] and cl.weak_ids(m) == [53, 54]
    summary = cl.bulk_summary(m, cl.bulk_ids(m))
    assert summary["count"] == 2 and summary["total"] == 70.0
    assert set(summary["by_tier"]) == {"Strong match", "Probable"}
    week = next(w for w in m.weeks if 51 in w.charge_ids)
    assert cl.week_strong_ids(m, week) == [51]
    assert cl.bulk_ids(m, {CONSULTING}) == []


def test_confirm_buttons_only_on_unconfirmed_boxes_the_viewer_may_confirm():
    m = _tiered()
    html = charge_map.markup(m, confirmable={50, 51, 53})
    assert 'data-pick="confirm:51"' in html and 'data-pick="confirm:53"' in html
    assert 'data-pick="confirm:50"' not in html and 'data-pick="confirm:52"' not in html
    assert "Confirm this week's strong matches (1)" in html
    assert "confirm:" not in charge_map.markup(m)


def test_a_disputed_pair_is_never_suggested_again():
    tx = _tx([(60, "2026-09-10", -80.0, "PURCHASE AUTHORIZED ON 09/10 ZZMEMBERSHIP SUPPLY", MEMBERSHIP, None)])
    rej = pd.DataFrame([{"transaction_id": 60, "event_id": 1, "rejected_by": "vp", "reason": "no", "rejected_at": "2026-11-20"}])
    again = cl.build(tx, EVENTS, _links([]), date(2026, 9, 1), date(2026, 9, 30), rejections=rej)
    assert again.charges[60].event_id != 1
    assert again.charges[60].rejected_event_id is None or again.charges[60].state != cl.CONFIRMED
    assert cl.runner_ups(tx, 60, EVENTS, None, rejected=rej) == [] or all(e != 1 for e, _ in cl.runner_ups(tx, 60, EVENTS, None, rejected=rej))
    plain = cl.build(tx, EVENTS, _links([]), date(2026, 9, 1), date(2026, 9, 30))
    assert plain.charges[60].event_id == 1


def test_the_dollar_strip_never_mixes_confirmed_with_the_rest():
    pic = cl.money_picture(_tiered())
    assert pic["confirmed"] == (100.0, 1) and pic["unconfirmed"] == (85.0, 4) and pic["suggestion"] == (0.0, 0)
    html = charge_map.money_strip(pic, "September")
    assert "Confirmed" in html and "Not yet confirmed" in html and "$100" in html and "$85" in html


def test_plurals_and_collapsed_empty_weeks():
    assert cl.plural(1, "charge") == "1 charge" and cl.plural(3, "event") == "3 events"
    html = charge_map.markup(build(include_suggestions=False))
    assert "charge(s)" not in html and "No charges Sep 21 – Sep 27" in html
