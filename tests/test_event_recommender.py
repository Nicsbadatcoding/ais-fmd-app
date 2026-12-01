"""
Event recommender (Events -> Plan): profiles from past events, recommendations
laid on a new semester, and the budget fit. Synthetic data only.
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from ais_fmd.domain import event_recommender as er

MEMBERSHIP, CONSULTING = 5, 7
TODAY = date(2026, 11, 27)
TERMS = pd.DataFrame({
    "TermID": ["f25", "s26", "f26"],
    "Semester": ["Fall 2025", "Spring 2026", "Fall 2026"],
    "start_date": ["2025-08-25", "2026-01-12", "2026-08-24"],
    "end_date": ["2025-12-12", "2026-04-24", "2026-12-11"],
})
# Weeks count from the usual start of the season (Spring Jan 5, Fall Aug 15), not the term rows.
STARTS = {"Fall 2025": date(2025, 8, 15), "Spring 2026": date(2026, 1, 5), "Fall 2026": date(2026, 8, 15)}


@pytest.fixture(autouse=True)
def _free_outings_shown_by_default(monkeypatch):
    """Most worlds here have no spending at all: show them, unless a test says include_free=False."""
    real = er.recommend
    monkeypatch.setattr(er, "recommend", lambda *a, **kw: real(*a, **{"include_free": True, **kw}))


class World:
    """Builds events/links/transactions frames one event at a time."""

    def __init__(self):
        self.events, self.links, self.txns = [], [], []

    def event(self, title, day, *, committee=MEMBERSHIP, attendance=None, start="18:30", location="Reitz"):
        eid = len(self.events) + 1
        self.events.append({"event_id": eid, "event_date": day.isoformat(), "title": title, "start_time": start,
                            "location": location, "committee_id": committee, "attendance": attendance,
                            "term_id": None})
        return eid

    def spend(self, event_id, amount, *, status="confirmed", confidence=None, category=MEMBERSHIP):
        tid = len(self.txns) + 1
        self.txns.append({"transactionid": tid, "transaction_date": "2026-01-01", "amount": -amount,
                          "budget_category": category})
        self.links.append({"transaction_id": tid, "event_id": event_id, "status": status,
                           "confidence": confidence})

    def frames(self):
        return (pd.DataFrame(self.events), pd.DataFrame(self.links), pd.DataFrame(self.txns))

    def profiles(self, committee=MEMBERSHIP, terms=TERMS):
        events, links, txns = self.frames()
        return er.build_profiles(events, links, txns, terms, committee, today=TODAY)


def at(semester: str, week: int, weekday: int = 2) -> date:
    start = STARTS[semester]
    day = start + timedelta(days=7 * week)
    return day + timedelta(days=(weekday - day.weekday()) % 7)


def gbm_world() -> World:
    """GBMs in weeks 1 and 3 (Wednesdays) of three semesters, plus a one-off tailgate."""
    w = World()
    for sem in STARTS:
        for week, att in ((1, 40), (3, 50)):
            w.event(f"GBM # {week}", at(sem, week), attendance=att)
    w.event("UF/Kentucky Tailgate", at("Fall 2026", 5, 5), attendance=60)
    w.event("UF/Florida Tailgate", at("Fall 2025", 6, 5), attendance=70)
    return w


def by_kind(profiles, kind):
    return next(p for p in profiles if p.kind == kind)


# --- estimate_cost --------------------------------------------------------------

def test_estimate_cost_is_fixed_plus_per_head_and_never_negative():
    assert er.estimate_cost(10, 2, 5) == 20
    assert er.estimate_cost(10, 2, None) == 10
    assert er.estimate_cost(-50, 1, 10) == 0


# --- profiles -------------------------------------------------------------------

def test_events_are_grouped_by_kind_and_ordinals_become_weeks():
    profiles = gbm_world().profiles()
    gbm = by_kind(profiles, "GBM")
    assert gbm.occurrences == 6 and gbm.semesters_seen == 3 and gbm.per_semester == 2
    assert gbm.typical_weeks == (1, 3)
    assert gbm.typical_weekday == 2 and gbm.typical_start == "18:30" and gbm.typical_location == "Reitz"
    assert gbm.median_attendance == 45
    assert gbm.last_semester == "Fall 2026"
    assert profiles[0].kind == "GBM"          # most held first
    assert by_kind(profiles, "Tailgate").occurrences == 2
    assert len(gbm.examples) <= 4


def test_future_events_and_other_committees_events_are_ignored():
    w = gbm_world()
    w.event("GBM # 9", TODAY + timedelta(days=3), attendance=10)
    w.event("Consulting Social", at("Fall 2026", 2), committee=CONSULTING)
    kinds = {p.kind for p in w.profiles()}
    assert "Consulting social" not in kinds
    assert by_kind(w.profiles(), "GBM").occurrences == 6


def test_no_history_returns_nothing():
    w = World()
    assert w.profiles() == []
    empty = pd.DataFrame(columns=["event_id", "event_date", "title", "committee_id"])
    assert er.build_profiles(empty, empty, empty, TERMS, MEMBERSHIP, today=TODAY) == []
    assert er.recommend([], "Spring 2027", (date(2027, 1, 5), date(2027, 5, 5))) == []
    assert gbm_world().profiles(committee=CONSULTING) == []


def test_missing_terms_fall_back_to_the_guessed_semester_window():
    profiles = gbm_world().profiles(terms=pd.DataFrame())
    assert by_kind(profiles, "GBM").semesters_seen == 3


def test_per_head_fit_recovers_fixed_and_per_head_cost():
    w = World()
    for i, att in enumerate((20, 40, 60, 80)):
        eid = w.event("Socials Mixer", at("Fall 2025", i + 1), attendance=att)
        w.spend(eid, 25 + 3 * att)
    mixer = by_kind(w.profiles(), "Mixer")
    assert mixer.cost_basis == "per-head fit"
    assert mixer.fixed_cost == pytest.approx(25, abs=0.1)
    assert mixer.per_head_cost == pytest.approx(3, abs=0.01)
    assert mixer.costed_events == 4


def test_average_scales_with_headcount_when_attendance_barely_varies():
    w = World()
    for i in range(3):
        eid = w.event("GBM", at("Fall 2025", i + 1), attendance=50)
        w.spend(eid, 200)
    gbm = by_kind(w.profiles(), "GBM")
    assert gbm.cost_basis == "average"
    assert gbm.fixed_cost == 0 and gbm.per_head_cost == pytest.approx(4.0)
    assert er.estimate_cost(gbm.fixed_cost, gbm.per_head_cost, 50) == pytest.approx(200)
    assert er.estimate_cost(gbm.fixed_cost, gbm.per_head_cost, 100) == pytest.approx(400)


def test_average_without_attendance_is_a_fixed_cost():
    w = World()
    eid = w.event("Bar golf", at("Fall 2025", 2))
    w.spend(eid, 90)
    profile = by_kind(w.profiles(), "Bar golf")
    assert profile.cost_basis == "average" and profile.fixed_cost == 90 and profile.per_head_cost == 0


def test_no_spending_means_zero_cost():
    profile = by_kind(gbm_world().profiles(), "GBM")
    assert profile.cost_basis == "no spending data"
    assert profile.fixed_cost == 0 and profile.per_head_cost == 0 and profile.costed_events == 0


def test_inferred_links_weigh_less_than_confirmed():
    def mean_for(status):
        w = World()
        a = w.event("Karaoke night", at("Fall 2025", 1), attendance=30)
        b = w.event("Karaoke night", at("Fall 2025", 3), attendance=30)
        w.spend(a, 100)                                        # confirmed, $100
        w.spend(b, 300, status=status, confidence=0.4)         # $300
        return by_kind(w.profiles(), "Karaoke night").per_head_cost * 30

    all_confirmed = mean_for("confirmed")       # (100 + 300) / 2
    with_inferred = mean_for("inferred")        # the inferred $300 counts for less
    assert all_confirmed == pytest.approx(200, abs=0.1)
    assert with_inferred < all_confirmed


def test_another_committees_spending_never_changes_costs():
    base = World()
    e = base.event("GBM", at("Fall 2025", 1), attendance=40)
    base.spend(e, 120)
    before = by_kind(base.profiles(), "GBM")

    extra = World()
    e = extra.event("GBM", at("Fall 2025", 1), attendance=40)
    extra.spend(e, 120)
    extra.spend(e, 9000, category=CONSULTING)       # same event, another committee's budget line
    after = by_kind(extra.profiles(), "GBM")
    assert (after.fixed_cost, after.per_head_cost) == (before.fixed_cost, before.per_head_cost)

    only_other = World()
    e = only_other.event("GBM", at("Fall 2025", 1), attendance=40)
    only_other.spend(e, 500, category=CONSULTING)
    assert by_kind(only_other.profiles(), "GBM").cost_basis == "no spending data"


def test_confidence_grows_with_history_and_is_capped():
    thin = World()
    thin.event("GBM", at("Fall 2026", 1), attendance=40)
    rich = World()
    for sem in STARTS:
        for week in (1, 2, 3, 4):
            e = rich.event("GBM", at(sem, week), attendance=40)
            rich.spend(e, 100)
    low = by_kind(thin.profiles(), "GBM").confidence
    high = by_kind(rich.profiles(), "GBM").confidence
    assert 0 < low < high <= 0.95


# --- recommendations ------------------------------------------------------------

SPRING_27 = (date(2027, 1, 11), date(2027, 5, 5))
SPRING_27_WEEK0 = date(2027, 1, 5)


def test_recommendations_land_in_the_window_on_the_usual_weekday():
    recs = er.recommend(gbm_world().profiles(), "Spring 2027", SPRING_27)
    gbms = [r for r in recs if r.kind == "GBM"]
    assert [r.title for r in gbms] == ["GBM #1", "GBM #2"]
    assert [r.key for r in gbms] == ["5|Spring 2027|GBM|1", "5|Spring 2027|GBM|2"]
    for r in recs:
        assert SPRING_27[0] <= r.event_date <= SPRING_27[1]
    assert all(r.event_date.weekday() == 2 for r in gbms)
    assert (gbms[0].event_date - SPRING_27_WEEK0).days // 7 == 1
    assert (gbms[1].event_date - SPRING_27_WEEK0).days // 7 == 3
    assert gbms[0].start_time == "18:30" and gbms[0].expected_attendance == 45
    assert [r.event_date for r in recs] == sorted(r.event_date for r in recs)
    assert "week" not in gbms[0].reason.lower()                       # no "week N" jargon
    assert gbms[0].when_text.startswith("usually Wednesdays around 6:30 PM")


def test_one_off_old_kinds_are_left_out_but_recent_ones_stay():
    w = World()
    w.event("Redneck Wedding", at("Fall 2025", 6, 4))           # once, an older semester
    w.event("Bar golf", at("Fall 2026", 4, 3))                  # twice, the latest semester
    w.event("Bar golf", at("Fall 2026", 8, 3))
    w.event("Bar golf", at("Spring 2026", 3, 3))
    w.event("Mixer", at("Fall 2026", 2, 3))                     # once, the latest semester
    profiles = w.profiles()
    assert {r.kind for r in er.recommend(profiles, "Spring 2027", SPRING_27)} == {"Bar golf"}
    both = er.recommend(profiles, "Spring 2027", SPRING_27, include_one_offs=True, any_season=True)
    assert {r.kind for r in both} == {"Bar golf", "Mixer"}      # the old one-off is still too old
    mixer = next(r for r in both if r.kind == "Mixer")
    golf = next(r for r in both if r.kind == "Bar golf")
    assert "Held once, in Fall 2026" in mixer.reason and mixer.priority < golf.priority
    assert er.recommend(profiles, "Spring 2027", SPRING_27, min_confidence=0.99) == []


def test_game_kinds_follow_the_games_not_history():
    w = World()
    w.event("UF/Kentucky Tailgate", at("Fall 2025", 5, 5), attendance=50)
    w.event("UF/Florida State Tailgate", at("Fall 2026", 6, 5), attendance=70)
    w.event("UF/Tennessee Watch Party", at("Fall 2026", 8, 5), attendance=30)
    w.event("UF/Florida State Watch Party", at("Fall 2025", 8, 5), attendance=30)
    window = (date(2027, 8, 23), date(2027, 12, 10))
    profiles = w.profiles()
    assert not [r for r in er.recommend(profiles, "Fall 2027", window) if r.kind in ("Tailgate", "Watch party")]
    games = [{"date": date(2027, 9, 4), "opponent": "South Alabama", "venue": "home"},
             {"date": None, "opponent": "Kentucky", "venue": "home"},
             {"date": date(2027, 10, 9), "opponent": "Tennessee", "venue": "away"},
             {"date": date(2027, 10, 30), "opponent": "Georgia", "venue": "neutral"},
             {"date": date(2027, 11, 27), "opponent": "Florida State", "venue": "home"}]
    recs = er.recommend(profiles, "Fall 2027", window, games=games)
    tails = {r.title: r for r in recs if r.kind == "Tailgate"}
    sa, ky, fsu = ("Tailgate \u00b7 vs South Alabama", "Tailgate \u00b7 vs Kentucky", "Tailgate \u00b7 vs Florida State")
    assert set(tails) == {sa, ky, fsu}
    assert tails[sa].event_date == date(2027, 9, 4) and not tails[sa].date_tba
    tba = tails[ky]
    assert tba.date_tba and tba.event_date == date(2027, 12, 4) and tba.event_date.weekday() == 5
    assert "Date to be announced" in tba.as_planned_event()["note"]
    watch = {r.title for r in recs if r.kind == "Watch party"}
    assert watch == {"Watch party \u00b7 at Tennessee", "Watch party \u00b7 vs Georgia"}
    # one tailgate a semester is usual: the rival ranks ahead of the non-conference game
    assert tails[fsu].priority > tails[sa].priority
    assert not [r for r in er.recommend(profiles, "Spring 2027", SPRING_27, any_season=True)
                if r.kind in ("Tailgate", "Watch party")]
    picked = pd.DataFrame({"event_date": ["2027-09-04"], "suggestion_key": [tails[sa].key]})
    assert sa not in {r.title for r in er.recommend(profiles, "Fall 2027", window, games=games, planned=picked)}


def test_dismissed_and_already_picked_keys_are_excluded():
    profiles = gbm_world().profiles()
    planned = pd.DataFrame({"event_date": ["2027-01-20"], "suggestion_key": ["5|Spring 2027|GBM|1"]})
    recs = er.recommend(profiles, "Spring 2027", SPRING_27, planned=planned,
                        dismissed={"5|Spring 2027|GBM|2"})
    assert not [r for r in recs if r.kind == "GBM"]
    assert not any(r.kind == "Tailgate" for r in er.recommend(profiles, "Spring 2027", SPRING_27, any_season=True))


def test_suggestions_avoid_planned_days_and_club_events():
    profiles = [p for p in gbm_world().profiles() if p.kind == "GBM"]
    plain = er.recommend(profiles, "Spring 2027", SPRING_27)
    first = plain[0].event_date
    planned = pd.DataFrame({"event_date": [first.isoformat()], "suggestion_key": [None]})
    club = pd.DataFrame({"event_date": [(first + timedelta(days=1)).isoformat()]})
    moved = er.recommend(profiles, "Spring 2027", SPRING_27, planned=planned, club_events=club)
    assert moved[0].event_date != first
    assert moved[0].event_date != first + timedelta(days=1)
    assert moved[0].event_date.weekday() == first.weekday()          # moved a week, not a day
    assert abs((moved[0].event_date - first).days) == 7
    assert len({r.event_date for r in moved}) == len(moved)


def test_as_planned_event_round_trips_the_fields():
    w = gbm_world()
    profiles = w.profiles()
    rec = next(r for r in er.recommend(profiles, "Spring 2027", SPRING_27) if r.title == "GBM #1")
    planned = rec.as_planned_event()
    assert planned["event_date"] == rec.event_date.isoformat()
    assert planned["title"] == "GBM #1" and planned["kind"] == "GBM"
    assert planned["suggestion_key"] == rec.key and planned["source"] == "suggested"
    assert planned["expected_attendance"] == 45
    assert planned["start_time"] == "18:30" and planned["location"] == "Reitz"
    assert planned["estimated_cost"] == round(rec.estimated_cost, 2)
    assert len(planned["note"]) <= 200


# --- budget fit -----------------------------------------------------------------

def _rec(key, priority, cost, day):
    return er.Recommendation(
        key=key, committee_id=MEMBERSHIP, semester="Spring 2027", kind="X", title=key, event_date=day,
        start_time=None, location=None, expected_attendance=None, fixed_cost=cost, per_head_cost=0.0,
        reason="", confidence=0.5, priority=priority)


def test_budget_fit_keeps_high_priority_items_and_marks_the_rest():
    d = date(2027, 2, 1)
    recs = [_rec("low", 1, 400, d), _rec("high", 9, 400, d + timedelta(days=2)),
            _rec("mid", 5, 150, d + timedelta(days=1))]
    fit = er.fit_to_budget(recs, 1000, 0.8, planned_cost=100)
    assert fit.target == pytest.approx(800) and fit.buffer == pytest.approx(200)
    status = {r.key: r.within_budget for r in fit.recommendations}
    assert status == {"high": True, "mid": True, "low": False}      # 100 + 400 + 150 = 650; low would hit 1050
    assert fit.suggested == pytest.approx(550)
    assert fit.remaining == pytest.approx(800 - 100 - 550)
    assert [r.key for r in fit.recommendations] == ["low", "mid", "high"]   # date order, none dropped
    assert all(r.within_budget for r in recs)                                # inputs not mutated


def test_budget_fit_without_a_budget_keeps_everything():
    recs = [_rec("a", 1, 400, date(2027, 2, 1))]
    for budget in (None, 0):
        fit = er.fit_to_budget(recs, budget)
        assert fit.target == 0 and fit.buffer == 0
        assert [r.within_budget for r in fit.recommendations] == [True]


def test_pipeline_is_fast_on_realistic_volume():
    w = World()
    for i in range(600):
        e = w.event(("GBM # %d" % (i % 7), "Passport: Trip", "UF/Team Watch Party", "Bar tab")[i % 4],
                    date(2024, 1, 10) + timedelta(days=i), attendance=20 + i % 40)
        for _ in range(5):
            w.spend(e, 30 + i % 50)
    profiles = w.profiles(terms=pd.DataFrame())
    assert profiles
    fit = er.fit_to_budget(er.recommend(profiles, "Spring 2027", SPRING_27), 5000)
    assert fit.recommendations


# --- tuning on real-world sheets ------------------------------------------------

def test_calendar_notes_and_other_committees_events_are_not_profiled():
    w = World()
    for title in ("Spring Break", "Thanksgiving Break", "Mod Break", "Holiday", "Veterans Day Event",
                  "Joe Office Hours", "Eboard Meeting", "Board Meeting*", "Mod 3 Start", "Orientation Week",
                  "Marketing Social", "Marketing Committee Social", "Consulting Social", "Treasury Workshop",
                  "PD Workshop", "Professional Development Mixer"):
        w.event(title, at("Fall 2026", 3))
        w.event(title, at("Fall 2026", 5))
    w.event("Passport: Pumpkins", at("Fall 2026", 4, 6))
    w.event("Passport: Pumpkins", at("Fall 2026", 6, 6))
    assert [p.kind for p in w.profiles()] == ["Passport outing"]
    # Consulting's own social is still its own.
    assert [p.kind for p in w.profiles(committee=CONSULTING)] == []   # events belong to Membership here
    c = World()
    c.event("Consulting Social", at("Fall 2026", 3), committee=CONSULTING)
    assert [p.kind for p in c.profiles(committee=CONSULTING)] == ["Consulting social"]


def test_speaker_names_in_a_gbm_title_do_not_drop_it():
    w = World()
    w.event("GBM 7 - President Panel (Leadership)", at("Fall 2026", 5))
    assert [p.kind for p in w.profiles()] == ["GBM"]


def test_kinds_group_ignoring_case_and_trailing_punctuation():
    w = World()
    w.event("Bar Golf", at("Fall 2025", 3))
    w.event("bar golf!", at("Fall 2026", 3))
    w.event("Bar golf*", at("Fall 2026", 6))
    profiles = w.profiles()
    assert len(profiles) == 1 and profiles[0].occurrences == 3


def test_post_gbm_socials_are_not_counted_as_gbms():
    w = World()
    w.event("GBM # 1", at("Fall 2026", 1), attendance=80)
    w.event("Post-GBM Social", at("Fall 2026", 1))
    kinds = {p.kind: p.occurrences for p in w.profiles()}
    assert kinds == {"GBM": 1, "Post-GBM social": 1}


def test_a_duplicate_calendar_entry_counts_once():
    w = World()
    w.event("GBM 1 - Welcome", at("Fall 2026", 1), attendance=100)
    w.event("GBM 1(0) - Welcome + Postgame", at("Fall 2026", 1))
    assert by_kind(w.profiles(), "GBM").occurrences == 1


@pytest.mark.parametrize("cells, expected", [
    (["7", "7", "7"], "19:00"),                      # bare 1-7 is evening
    (["06:30", "06:30"], "18:30"),
    (["8:00", "8:00"], "08:00"),                     # bare 8-11 stays morning...
    (["8", "8", "7:30 PM", "9 PM"], "20:00"),        # ...unless the kind's explicit times are evening
    (["1-2PM"], "13:00"),
    (["4:30-5:30pm"], "16:30"),
    (["8pm-10pm"], "20:00"),
    (["18:30"], "18:30"),
    (["00:00", None], None),
])
def test_start_times_read_bare_hours_as_evening(cells, expected):
    resolved = er._resolve_starts(cells)
    assert er._mode(resolved) == expected


def test_retired_budget_lines_still_count_toward_their_committee():
    w = World()
    e = w.event("GBM", at("Fall 2025", 1), attendance=50, committee=6)
    w.spend(e, 100, category=8)           # Meeting Food, now Operations
    assert by_kind(w.profiles(committee=6), "GBM").costed_events == 1


def test_thin_coverage_is_named_and_uses_each_costed_events_own_attendance():
    w = World()
    for i in range(10):                    # ten big GBMs, none costed
        w.event("GBM", at("Fall 2025", i), attendance=100)
    for i, att in enumerate((10, 20)):     # two small ones with food linked
        e = w.event("GBM", at("Fall 2026", i), attendance=att)
        w.spend(e, 40)
    gbm = by_kind(w.profiles(), "GBM")
    assert gbm.occurrences == 12 and gbm.costed_events == 2
    assert gbm.costed_share == pytest.approx(2 / 12, abs=0.001)
    assert gbm.cost_basis == "average of 2 events with spending"
    assert gbm.fixed_cost == 0
    assert gbm.per_head_cost == pytest.approx((40 / 10 + 40 / 20) / 2)      # not 80 / median 100
    assert gbm.median_attendance == 100
    reason = er.recommend([gbm], "Spring 2027", SPRING_27, any_season=True)[0].reason
    assert "2 of 12" in reason and "may be low" in reason and "floor" not in reason and "costed" not in reason

    covered = World()
    for i in range(2):
        e = covered.event("GBM", at("Fall 2026", i), attendance=40)
        covered.spend(e, 80)
    assert by_kind(covered.profiles(), "GBM").cost_basis.startswith("average, rough per-head")   # only 2 headcounts
    assert by_kind(covered.profiles(), "GBM").costed_share == 1.0


# --- trust signals (council #3, #4) ---------------------------------------------

def _costed_world(kind="GBM", costs=(100, 120, 140, 160, 180), att=50, semesters=("Fall 2025", "Spring 2026", "Fall 2026")):
    w = World()
    for i, cost in enumerate(costs):
        e = w.event(kind, at(semesters[i % len(semesters)], 1 + i // len(semesters)), attendance=att + i)
        w.spend(e, cost)
    return w


def test_cost_range_is_the_middle_half_and_small_samples_use_min_max():
    gbm = by_kind(_costed_world().profiles(), "GBM")
    assert (gbm.cost_low, gbm.cost_high) == (120, 160)
    assert gbm.headcount_events == 5
    two = by_kind(_costed_world(costs=(100, 300)).profiles(), "GBM")
    assert (two.cost_low, two.cost_high) == (100, 300)
    none = by_kind(gbm_world().profiles(), "GBM")
    assert none.cost_low is None and none.cost_high is None and none.cost_level == "none"


def test_cost_level_and_check_reason():
    solid = by_kind(_costed_world().profiles(), "GBM")
    assert solid.cost_level == "solid" and solid.check_reason is None

    one = World()
    e = one.event("Brunch", at("Fall 2025", 2), attendance=40)
    one.spend(e, 760)
    brunch = by_kind(one.profiles(), "Brunch")
    assert brunch.check_reason == "Based on one payment of $760 that may cover more than this event."
    assert brunch.cost_level == "rough"

    lump = World()
    for i, cost in enumerate((20, 30, 25, 900)):         # one charge is nearly everything
        e = lump.event("Formal", at("Fall 2025", i + 1), attendance=40)
        lump.spend(e, cost)
    formal = by_kind(lump.profiles(), "Formal")
    assert "$900" in formal.check_reason and formal.cost_level == "rough"


def test_per_head_far_from_the_committees_norm_is_flagged():
    w = World()
    for kind, cost in (("GBM", 100), ("Mixer", 110), ("Bar golf", 120), ("Formal", 5000)):
        for i in range(4):
            e = w.event(kind, at("Fall 2025", i + 1), attendance=50)
            w.spend(e, cost)
    profiles = w.profiles()
    assert by_kind(profiles, "Formal").check_reason and "a person" in by_kind(profiles, "Formal").check_reason
    assert by_kind(profiles, "GBM").check_reason is None


def test_happens_level():
    assert by_kind(_costed_world().profiles(), "GBM").happens_level == "reliable"
    w = World()
    w.event("Mixer", at("Fall 2025", 2))
    w.event("Mixer", at("Fall 2026", 2))
    assert by_kind(w.profiles(), "Mixer").happens_level == "occasional"
    w.event("Redneck Wedding", at("Fall 2025", 6, 4))
    assert by_kind(w.profiles(), "Redneck Wedding").happens_level == "rare"


def test_thin_per_head_prefers_a_fixed_median_cost_with_one_headcount():
    w = World()
    a = w.event("GBM", at("Fall 2025", 1), attendance=40)
    b = w.event("GBM", at("Fall 2025", 2))
    c = w.event("GBM", at("Fall 2025", 3))
    for e, cost in ((a, 100), (b, 300), (c, 200)):
        w.spend(e, cost)
    gbm = by_kind(w.profiles(), "GBM")
    assert gbm.headcount_events == 1 and gbm.per_head_cost == 0 and gbm.fixed_cost == 200

    two = World()
    for i, (att, cost) in enumerate(((40, 120), (60, 150))):
        e = two.event("GBM", at("Fall 2025", i + 1), attendance=att)
        two.spend(e, cost)
    gbm2 = by_kind(two.profiles(), "GBM")
    assert gbm2.headcount_events == 2 and gbm2.per_head_cost > 0 and "rough per-head" in gbm2.cost_basis
    assert "per-person rate is rough" in er.recommend([gbm2], "Fall 2027", (date(2027, 8, 23), date(2027, 12, 10)))[0].reason


def test_when_text_is_plain_and_only_quotes_an_agreed_time():
    gbm = by_kind(gbm_world().profiles(), "GBM")
    assert gbm.when_text == "usually Wednesdays around 6:30 PM, about 2 a semester"
    assert "week" not in gbm.when_text.lower()

    w = World()
    for i, start in enumerate(("18:30", "11:00", "21:30")):           # no agreement
        w.event("Mixer", at("Fall 2025", i + 1), start=start)
    assert " around " not in by_kind(w.profiles(), "Mixer").when_text

    one = World()
    one.event("Bonfire", date(2025, 10, 18), start="19:00")
    assert by_kind(one.profiles(), "Bonfire").when_text == "usually a Saturday in mid-October around 7:00 PM"

    once = World()
    for sem, day in (("Fall 2025", date(2025, 9, 3)), ("Fall 2026", date(2026, 9, 2))):
        once.event("Mixer", day, start="19:00")
    assert by_kind(once.profiles(), "Mixer").when_text == "once a semester, usually early September around 7:00 PM"


def test_seasons_and_out_of_season_kinds_are_not_suggested():
    w = World()
    for yr, sem in ((2025, "Fall 2025"), (2026, "Fall 2026")):
        w.event("Halloween Party", date(yr, 10, 29))
        w.event("Halloween Party", date(yr, 10, 24))
    party = by_kind(w.profiles(), "Halloween Party")
    assert party.seasons == ("Fall",)
    assert er.recommend([party], "Spring 2027", SPRING_27) == []
    assert er.recommend([party], "Spring 2027", SPRING_27, any_season=True)
    assert er.recommend([party], "Fall 2027", (date(2027, 8, 23), date(2027, 12, 10)))


def test_clashes_move_a_week_then_a_day_and_when_text_never_lies_about_the_weekday():
    profiles = [p for p in gbm_world().profiles() if p.kind == "GBM"]
    plain = er.recommend(profiles, "Spring 2027", SPRING_27)
    first = plain[0].event_date
    # Every Wednesday-ish slot inside the window is taken, so only a day shift is left.
    wednesdays = [first + timedelta(days=7 * k) for k in range(-3, 20)]
    busy = pd.DataFrame({"event_date": [d.isoformat() for d in wednesdays
                                        if SPRING_27[0] <= d <= SPRING_27[1] and abs((d - first).days) <= 14]})
    moved = er.recommend(profiles, "Spring 2027", SPRING_27, planned=busy)
    shifted = [r for r in moved if r.event_date.weekday() != 2]
    assert shifted, "expected at least one day-shifted suggestion"
    for r in shifted:
        assert "Wednesday" not in r.when_text and "Wednesday" not in r.reason
    for r in moved:
        if r.event_date.weekday() == 2:
            assert "Wednesdays" in r.when_text


def test_location_is_never_nan_none_or_empty():
    w = World()
    for i, loc in enumerate((float("nan"), "None", "", "nan", None)):
        w.event("GBM", at("Fall 2025", i + 1), location=loc)
    gbm = by_kind(w.profiles(), "GBM")
    assert gbm.typical_location is None
    assert er.recommend([gbm], "Fall 2027", (date(2027, 8, 23), date(2027, 12, 10)))[0].location is None


def test_reason_is_plain_language():
    gbm = by_kind(_costed_world().profiles(), "GBM")
    reason = er.recommend([gbm], "Spring 2027", SPRING_27)[0].reason
    assert reason.startswith("Held 5 times over 3 semesters.")
    assert "Cost from 5 past GBMs (all had a headcount): usually $120\u2013$160." in reason
    for word in ("costed", "floor", "week "):
        assert word not in reason
    small = by_kind(_costed_world(costs=(100, 200)).profiles(), "GBM")
    assert "a rough guess" in er.recommend([small], "Spring 2027", SPRING_27)[0].reason
    none = by_kind(gbm_world().profiles(), "GBM")
    assert "free outing" in er.recommend([none], "Spring 2027", SPRING_27)[0].reason


def test_budget_total_leaves_out_unknown_and_suspect_costs():
    solid = by_kind(_costed_world().profiles(), "GBM")
    unknown = by_kind(gbm_world().profiles(), "GBM")
    recs = er.recommend([solid], "Spring 2027", SPRING_27)
    recs += [replace_key(r, "u") for r in er.recommend([unknown], "Spring 2027", SPRING_27)]
    assert any(r.excluded_from_total for r in recs) and any(not r.excluded_from_total for r in recs)
    fit = er.fit_to_budget(recs, 100000)
    counted = [r for r in fit.recommendations if not r.excluded_from_total]
    assert fit.not_counted == len(recs) - len(counted) > 0
    assert fit.suggested == pytest.approx(sum(r.estimated_cost for r in counted))
    assert all(r.within_budget for r in fit.recommendations if r.excluded_from_total)
    assert er.fit_to_budget(recs, None).not_counted == fit.not_counted


def replace_key(rec, tag):
    from dataclasses import replace
    return replace(rec, key=rec.key + tag)


def test_rare_and_check_cards_rank_lower():
    def first_priority(profile):
        return er.recommend([profile], "Fall 2027", (date(2027, 8, 23), date(2027, 12, 10)), include_one_offs=True)[0].priority

    base = by_kind(_costed_world().profiles(), "GBM")
    from dataclasses import replace
    assert first_priority(replace(base, check_reason="look")) < first_priority(base)
    assert first_priority(replace(base, happens_level="rare")) < first_priority(base)


def test_evidence_rows_newest_first_max_twelve_with_dollars():
    w = World()
    for i in range(15):
        e = w.event("GBM", date(2026, 1, 7) + timedelta(days=7 * i), attendance=30 + i)
        if i % 2 == 0:
            w.spend(e, 50 + i, status="confirmed" if i % 4 == 0 else "inferred", confidence=0.7)
    gbm = by_kind(w.profiles(), "GBM")
    rows = gbm.evidence_rows
    assert len(rows) == 12 and [r[0] for r in rows] == sorted((r[0] for r in rows), reverse=True)
    day, title, att, linked, confirmed = rows[0]
    assert title == "GBM" and att is not None
    assert (linked is None) == (rows[1][3] is not None)               # alternate events are costed
    costed = next(r for r in rows if r[3] is not None)
    assert costed[4] in (0.0, costed[3])                             # confirmed never exceeds linked


def test_recommendation_properties_are_none_safe():
    bare = _rec("k", 1, 10, date(2027, 2, 1))
    assert bare.happens_level is None and bare.cost_level is None and bare.check_reason is None
    assert bare.cost_low is None and bare.cost_high is None and bare.excluded_from_total is False
    assert bare.when_text == ""


def _spend_world(purpose="Meeting Food", per_semester=(300, 320, 340), committee=MEMBERSHIP):
    """GBMs, two a semester over three semesters; spending only on a purpose, never linked to an event."""
    w = World()
    days = []
    for sem in ("Fall 2025", "Spring 2026", "Fall 2026"):
        days += [(sem, at(sem, 2)), (sem, at(sem, 4))]
    for _sem, day in days:
        w.event("GBM", day, attendance=50, committee=committee)
    events, links, _ = w.frames()
    rows = [{"transactionid": 100 + i, "transaction_date": (day + timedelta(days=1)).isoformat(),
             "amount": -2 * per_semester[i], "budget_category": MEMBERSHIP, "purpose": purpose}
            for i, (_sem, day) in enumerate(days[::2])]
    return events, pd.DataFrame(columns=["transaction_id", "event_id", "status", "confidence"]), pd.DataFrame(rows)


def estimate(profile):
    return er.estimate_cost(profile.fixed_cost, profile.per_head_cost, profile.median_attendance)


def test_line_based_cost_per_event_from_the_kinds_own_purpose():
    # Meeting Food is Operations' by the 2026-12-01 ruling (categories.PURPOSE_COMMITTEE),
    # whatever line it was booked to.
    events, links, txns = _spend_world(committee=6)
    gbm = by_kind(er.build_profiles(events, links, txns, TERMS, 6, today=TODAY), "GBM")
    assert gbm.costed_events == 6 and not gbm.free_event
    assert gbm.line_basis and "Meeting Food" in gbm.line_basis and "3 semesters" in gbm.line_basis
    assert 300 <= estimate(gbm) <= 340
    assert 300 <= gbm.cost_low <= gbm.cost_high <= 340
    rec = er.recommend([gbm], "Spring 2027", SPRING_27)[0]
    assert "from Meeting Food spending" in rec.reason


def test_line_costs_apply_only_to_their_own_purpose_and_committee_lines():
    events, links, txns = _spend_world(purpose="Social Events")
    gbm = by_kind(er.build_profiles(events, links, txns, TERMS, MEMBERSHIP, today=TODAY), "GBM")
    assert gbm.line_basis is None and gbm.free_event
    events, links, txns = _spend_world()
    txns["budget_category"] = 3
    gbm = by_kind(er.build_profiles(events, links, txns, TERMS, MEMBERSHIP, today=TODAY), "GBM")
    assert gbm.line_basis is None


def test_formal_and_semi_formal_split_by_season():
    w = World()
    w.event("Formal", at("Spring 2026", 8, 5), attendance=80)
    w.event("Semi-formal", at("Fall 2025", 10, 5), attendance=80)
    w.event("Semi-formal", at("Fall 2026", 10, 5), attendance=80)
    events, links, _ = w.frames()
    links = pd.DataFrame(columns=["transaction_id", "event_id", "status", "confidence"])
    txns = pd.DataFrame([
        {"transactionid": 1, "transaction_date": "2026-03-10", "amount": -4000, "budget_category": MEMBERSHIP, "purpose": "Formal"},
        {"transactionid": 2, "transaction_date": "2025-11-01", "amount": -900, "budget_category": MEMBERSHIP, "purpose": "Formal"},
        {"transactionid": 3, "transaction_date": "2026-11-01", "amount": -1100, "budget_category": MEMBERSHIP, "purpose": "Formal"}])
    profiles = er.build_profiles(events, links, txns, TERMS, MEMBERSHIP, today=TODAY)
    assert estimate(by_kind(profiles, "Formal")) == 4000
    assert 900 <= estimate(by_kind(profiles, "Semi-formal")) <= 1100


def test_events_with_no_spending_at_all_are_free_outings_left_out_by_default():
    w = World()
    for sem in ("Fall 2025", "Spring 2026", "Fall 2026"):
        w.event("Basketball game", at(sem, 4, 5))
        e = w.event("Bar tab", at(sem, 6))
        w.spend(e, 120)
    profiles = w.profiles()
    assert by_kind(profiles, "Basketball game").free_event and not by_kind(profiles, "Bar tab").free_event
    window = (date(2027, 8, 23), date(2027, 12, 10))

    def kinds(**kw):
        return {r.kind for r in er.recommend(profiles, "Fall 2027", window, any_season=True, **kw)}
    assert "Basketball game" not in kinds(include_free=False)
    assert "Basketball game" in kinds(include_free=True) and "Bar tab" in kinds(include_free=False)


def test_a_gbm_is_never_dropped_as_another_committees_event():
    w = World()
    for sem in ("Fall 2025", "Spring 2026", "Fall 2026"):
        w.event("Membership GBM: Marketing speaker", at(sem, 3), committee=6)
        w.event("GBM", at(sem, 5), committee=6)
    assert by_kind(w.profiles(committee=6), "GBM").occurrences >= 3
