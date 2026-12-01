"""
The Plan view (views/EventPlan.py), 2026-11-27.

Headless page runs against a private copy of the seeded sandbox database. The
recommender is replaced by a fixed one (its own tests live elsewhere), so what
is checked here is the page: suggestions are ghosts until picked, picking saves
a planned event that remembers where it came from, dismissing sticks, a VP can
only plan their own committee, the president can only look, and the budget bar
adds up.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from ais_fmd import auth
from ais_fmd.data import repositories as repo
from ais_fmd.data.sqlite_backend import SqliteBackend
from ais_fmd.domain import event_ideas
from ais_fmd.domain import event_recommender as recommender

from tests.test_views import ROOT, TIMEOUT, assert_clean, seeded_db, use_db  # noqa: F401

PAGE = ROOT / "ais_fmd" / "views" / "EventPlan.py"
MEMBERSHIP, CONSULTING = 5, 7
OFFICER = auth.Role.OFFICER


def _recs(semester, window, committee_id=MEMBERSHIP):
    start = window[0] + timedelta(days=14)

    def make(n, kind, offset, people, per_head, fixed, priority):
        return recommender.Recommendation(
            key=f"{committee_id}|{semester}|{kind}|{n}", committee_id=committee_id, semester=semester, kind=kind,
            title=kind, event_date=start + timedelta(days=offset), start_time="18:30", location="Reitz Union",
            expected_attendance=people, fixed_cost=fixed, per_head_cost=per_head, reason=f"Held often: {kind}.",
            confidence=0.8, priority=priority,
        )

    return [make(1, "GBM", 0, 50, 4.0, 100.0, 3), make(2, "Social", 7, 40, 5.0, 0.0, 2),
            make(3, "Formal", 21, 100, 20.0, 500.0, 1)]


@pytest.fixture
def fixed_recommender(monkeypatch):
    """One profile and three suggestions: GBM $300, Social $200, Formal $2,500."""
    monkeypatch.setattr(recommender, "build_profiles", lambda *a, **k: [object()])

    def recommend(profiles, semester, window, *, planned=None, dismissed=frozenset(), club_events=None):
        picked = set(planned["suggestion_key"].dropna()) if planned is not None else set()
        return [r for r in _recs(semester, window) if r.key not in picked and r.key not in dismissed]

    monkeypatch.setattr(recommender, "recommend", recommend)


def run_as(role, committee_id=None, **session) -> AppTest:
    app = AppTest.from_file(str(PAGE), default_timeout=TIMEOUT)
    app.session_state[auth.SESSION_KEY] = auth.Identity(email="vp@sandbox.local", role=role, committee_id=committee_id)
    for key, value in session.items():
        app.session_state[key] = value
    return app.run()


def _semester(app) -> str:
    return app.selectbox(key="event_plan_semester").value


def _saved(semester, committee=MEMBERSHIP):
    return SqliteBackend().fetch_planned_events((committee,), semester)


def _button(app, label_start):
    return next(b for b in app.button if b.label.startswith(label_start))


def _first(app, key_start):
    return next(b for b in app.button if b.key and b.key.startswith(key_start))


def _caption(app) -> str:
    return " ".join(str(c.value) for c in app.caption)


def _cards(app):
    return [b.key for b in app.button if b.key and b.key.startswith("event_plan_pick_")]


def _pick_button(app, key):
    wk = hashlib.md5(key.encode("utf-8")).hexdigest()[:10]
    return next(b for b in app.button if b.key == f"event_plan_pick_{wk}")


def _open_dialog(app, target):
    """A dialog opens for one run (the page pops the request); ask again before each run that needs it."""
    app.session_state["event_plan_open"] = target
    return app


def _trigger(**action) -> str:
    return json.dumps(action) + "|1"


def _dialog_prefix(app) -> str:
    return [t.key for t in app.text_input if t.key.endswith("_title")][0][: -len("title")]


def test_a_vp_sees_suggestions_as_ghosts_and_nothing_planned(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    assert_clean(app, "Plan as the Membership VP")
    assert len(_cards(app)) == 3
    assert _saved(_semester(app)).empty, "suggestions are not saved until picked"


def test_picking_a_suggestion_saves_it_with_its_source_and_it_leaves_the_list(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    # Change the headcount first: the saved cost is fixed + per head x people.
    next(n for n in app.number_input if n.key.startswith("event_plan_people_")).set_value(60).run()
    _first(app, "event_plan_pick_").click().run()
    assert_clean(app, "after picking")
    saved = _saved(semester)
    assert len(saved) == 1
    row = saved.iloc[0]
    assert row["source"] == "suggested" and row["suggestion_key"] == f"{MEMBERSHIP}|{semester}|GBM|1"
    assert row["expected_attendance"] == 60 and row["estimated_cost"] == pytest.approx(100 + 4 * 60)
    assert row["start_time"] == "18:30" and row["location"] == "Reitz Union"
    assert len(_cards(app)) == 2


def test_dismissing_sticks_across_sessions_and_can_be_restored(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    _first(app, "event_plan_skip_").click().run()
    assert_clean(app, "after dismissing")
    assert SqliteBackend().fetch_event_plan_settings(MEMBERSHIP, semester)["dismissed_keys"] == [
        f"{MEMBERSHIP}|{semester}|GBM|1"]
    fresh = run_as(OFFICER, MEMBERSHIP)
    assert len(_cards(fresh)) == 2
    _button(fresh, "Restore skipped").click().run()
    assert SqliteBackend().fetch_event_plan_settings(MEMBERSHIP, semester)["dismissed_keys"] == []


def test_the_budget_bar_adds_up_and_follows_a_suggestions_headcount(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    app.number_input(key=f"event_plan_assumed_{MEMBERSHIP}_{semester}").set_value(1000.0).run()
    text = _caption(app).replace("\\", "")
    # Target 80% of $1,000 = $800: GBM $300 and Social $200 fit, the $2,500 Formal does not.
    assert "Budget $1,000, assumed" in text and "Target 80% = $800" in text
    assert "Suggestions that fit $500" in text and "Still to plan $300" in text
    bar = next(m for m in app.markdown if 'role="img"' in str(m.value))
    html = str(bar.value)
    assert "Keep free &#36;200" in html and "Target 80%" in html and "assumed" in html
    assert not any(m.label == "Budget" for m in app.metric), "the six-metric row is one caption now"
    next(n for n in app.number_input if n.key.startswith("event_plan_people_")).set_value(100).run()
    assert "Suggestions that fit $700" in _caption(app).replace("\\", "")


def test_the_share_slider_is_saved(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    app.slider(key=f"event_plan_share_{MEMBERSHIP}_{semester}").set_value(60).run()
    assert SqliteBackend().fetch_event_plan_settings(MEMBERSHIP, semester)["budget_share"] == pytest.approx(0.6)


def test_dragging_a_planned_chip_saves_only_the_new_date(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    _first(app, "event_plan_pick_").click().run()
    row = _saved(semester).iloc[0]
    target = (pd.to_datetime(row["event_date"]).date() + timedelta(days=3)).isoformat()
    app.session_state["event_plan_inject"] = _trigger(type="move", id=f"p:{int(row['planned_event_id'])}", date=target)
    app.run()
    assert_clean(app, "after a drag")
    moved = _saved(semester).iloc[0]
    assert str(moved["event_date"])[:10] == target
    assert moved["source"] == "suggested" and moved["start_time"] == "18:30"
    assert moved["estimated_cost"] == row["estimated_cost"]


def test_dragging_a_ghost_changes_its_date_but_saves_nothing(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    key = f"{MEMBERSHIP}|{semester}|GBM|1"
    target = (event_ideas.guess_window(semester)[0] + timedelta(days=30)).isoformat()
    app.session_state["event_plan_inject"] = _trigger(type="move", id=f"s:{key}", date=target)
    app.run()
    assert _saved(semester).empty
    _pick_button(app, key).click().run()
    assert str(_saved(semester).iloc[0]["event_date"])[:10] == target, "the dragged date is what gets saved"


def test_dropping_outside_the_semester_is_refused(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    _first(app, "event_plan_pick_").click().run()
    row = _saved(semester).iloc[0]
    app.session_state["event_plan_inject"] = _trigger(type="move", id=f"p:{int(row['planned_event_id'])}", date="2020-01-01")
    app.run()
    assert str(_saved(semester).iloc[0]["event_date"]) == str(row["event_date"])


def test_the_editor_dialog_saves_every_field_and_delete_asks_first(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    _first(app, "event_plan_pick_").click().run()
    planned_id = str(int(_saved(semester).iloc[0]["planned_event_id"]))
    target = ("planned", planned_id)
    app = _open_dialog(app, target).run()
    assert_clean(app, "dialog open")
    prefix = _dialog_prefix(app)
    app.text_input(key=prefix + "title").set_value("Kickoff GBM")
    app.text_input(key=prefix + "start").set_value("19:00")
    app.number_input(key=prefix + "fixed").set_value(50.0)
    app.number_input(key=prefix + "people").set_value(10)
    app.number_input(key=prefix + "head").set_value(2.0)
    _open_dialog(app, target)
    next(b for b in app.button if b.key == prefix + "save").click().run()
    row = _saved(semester).iloc[0]
    assert row["title"] == "Kickoff GBM" and row["start_time"] == "19:00"
    assert row["estimated_cost"] == pytest.approx(70.0) and row["source"] == "suggested"

    app = _open_dialog(app, target).run()
    _open_dialog(app, target)
    next(b for b in app.button if b.key == prefix + "delete").click().run()
    assert len(_saved(semester)) == 1, "asked first, nothing deleted yet"
    app = _open_dialog(app, target).run()  # a real dialog redraws itself; a test run has to ask again
    assert any("Delete Kickoff GBM?" in str(w.value) for w in app.warning)
    _open_dialog(app, target)
    next(b for b in app.button if b.key == prefix + "yes").click().run()
    assert _saved(semester).empty


def test_a_bad_time_is_refused_and_nothing_is_saved(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    semester = _semester(run_as(OFFICER, MEMBERSHIP))
    app = run_as(OFFICER, MEMBERSHIP, event_plan_open=("new", None))
    prefix = _dialog_prefix(app)
    app.text_input(key=prefix + "title").set_value("Bowling")
    app.text_input(key=prefix + "start").set_value("7pm")
    _open_dialog(app, ("new", None))
    next(b for b in app.button if b.key == prefix + "save").click().run()
    assert _saved(semester).empty and any("18:30" in str(w.value) for w in app.warning)


def test_clicking_an_empty_day_adds_a_manual_event(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    semester = _semester(run_as(OFFICER, MEMBERSHIP))
    day = (event_ideas.guess_window(semester)[0] + timedelta(days=10)).isoformat()
    app = run_as(OFFICER, MEMBERSHIP, event_plan_inject=_trigger(type="add", date=day))
    assert_clean(app, "add dialog")
    prefix = _dialog_prefix(app)
    assert app.date_input(key=prefix + "day").value.isoformat() == day
    app.text_input(key=prefix + "title").set_value("Study break")
    app.session_state["event_plan_inject"] = _trigger(type="add", date=day)
    next(b for b in app.button if b.key == prefix + "save").click().run()
    row = _saved(semester).iloc[0]
    assert row["source"] == "manual" and str(row["event_date"])[:10] == day and pd.isna(row["suggestion_key"])


def test_add_all_that_fit_adds_only_what_fits_the_budget(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    app.number_input(key=f"event_plan_assumed_{MEMBERSHIP}_{semester}").set_value(1000.0).run()
    _button(app, "Add all that fit").click().run()
    assert _saved(semester).empty, "asks once before adding"
    assert any(r"Adds 2 events, \$500." in str(w.value) for w in app.warning)
    _button(app, "Yes, add them").click().run()
    assert sorted(_saved(semester)["title"]) == ["GBM", "Social"]


def test_a_vp_plans_only_their_own_committee(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, CONSULTING)
    semester = _semester(app)
    assert all(s.key != "event_plan_committee" for s in app.selectbox), "a VP gets no committee picker"
    _first(app, "event_plan_pick_").click().run()
    assert len(_saved(semester, CONSULTING)) == 1 and _saved(semester, MEMBERSHIP).empty
    # Even asked directly, the write layer refuses another committee's plan.
    result, _ = repo.save_planned_event(MEMBERSHIP, semester, {"title": "Sneaky"}, (CONSULTING,), "vp@sandbox.local")
    assert result.error and _saved(semester, MEMBERSHIP).empty


def test_the_president_can_look_but_not_change(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(auth.Role.PRESIDENT)
    assert_clean(app, "Plan as the President")
    assert app.selectbox(key="event_plan_committee") is not None, "the president picks a committee"
    assert all(b.disabled for b in app.button if b.key and b.key.startswith(("event_plan_pick_", "event_plan_skip_")))
    assert not any(b.label == "Add event" for b in app.button)
    semester = _semester(app)
    day = (event_ideas.guess_window(semester)[0] + timedelta(days=5)).isoformat()
    app.session_state["event_plan_inject"] = _trigger(type="add", date=day)
    app.run()
    assert not any(t.key.endswith("_title") for t in app.text_input), "no add dialog for a read-only identity"
    assert _saved(semester).empty


def test_the_treasurer_can_plan_any_vp_committee(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(auth.Role.TREASURER)
    semester = _semester(app)
    app.selectbox(key="event_plan_committee").set_value("Consulting").run()
    _first(app, "event_plan_pick_").click().run()
    assert len(_saved(semester, CONSULTING)) == 1 and _saved(semester, MEMBERSHIP).empty


def test_no_history_still_allows_adding_by_hand(seeded_db, use_db, monkeypatch):
    use_db(seeded_db)
    monkeypatch.setattr(recommender, "build_profiles", lambda *a, **k: [])
    app = run_as(OFFICER, MEMBERSHIP)
    assert_clean(app, "no history")
    assert "nothing to suggest" in " ".join(str(c.value) for c in app.caption)
    assert any(b.label == "Add event" for b in app.button)


def test_a_member_is_turned_away(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(auth.Role.MEMBER)
    assert not app.exception and any("access required" in str(w.value).lower() for w in app.warning)


def test_the_real_recommender_runs_on_the_seeded_history(seeded_db, use_db):
    """No stand-ins: the page works end to end on whatever history the sandbox has."""
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    assert_clean(app, "Plan with the real recommender")


def test_repeated_kinds_share_one_card_and_over_budget_ones_are_collapsed(seeded_db, use_db, monkeypatch):
    use_db(seeded_db)
    monkeypatch.setattr(recommender, "build_profiles", lambda *a, **k: [object()])

    def recommend(profiles, semester, window, **kw):
        recs = []
        for n in range(3):
            recs += [r for r in _recs(semester, window) if r.kind == "GBM"][:1]
        return [recommender.Recommendation(**{**r.__dict__, "key": f"{r.key}-{i}", "event_date": r.event_date + timedelta(days=7 * i)})
                for i, r in enumerate(recs)] + [r for r in _recs(semester, window) if r.kind == "Formal"]

    monkeypatch.setattr(recommender, "recommend", recommend)
    app = run_as(OFFICER, MEMBERSHIP)
    assert_clean(app, "grouped suggestions")
    semester = _semester(app)
    app.number_input(key=f"event_plan_assumed_{MEMBERSHIP}_{semester}").set_value(2000.0).run()
    text = " ".join(str(m.value) for m in app.markdown)
    assert text.count("GBM · 3 this semester") == 1, "one card for the three GBMs"
    assert any(b.label == "Add all 3" for b in app.button)
    assert any(e.label.startswith("Over the budget (1)") for e in app.expander)


def test_explain_this_only_shows_when_the_helper_is_available(seeded_db, use_db, fixed_recommender, monkeypatch):
    import sys
    import types

    use_db(seeded_db)
    assert not any(b.label == "Explain this" for b in run_as(OFFICER, MEMBERSHIP).button)
    fake = types.SimpleNamespace(available=lambda: True, explain=lambda rec, actor=None, backend=None: f"Because of {rec.kind}.")
    monkeypatch.setitem(sys.modules, "ais_fmd.domain.event_explain", fake)
    app = run_as(OFFICER, MEMBERSHIP)
    next(b for b in app.button if b.label == "Explain this").click().run()
    assert any("Because of" in str(c.value) for c in app.caption)


def test_undo_takes_back_an_add(seeded_db, use_db, fixed_recommender):
    use_db(seeded_db)
    app = run_as(OFFICER, MEMBERSHIP)
    semester = _semester(app)
    _first(app, "event_plan_pick_").click().run()
    assert len(_saved(semester)) == 1
    app.button(key="event_plan_undo_btn").click().run()
    assert _saved(semester).empty
