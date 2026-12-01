"""
The drag-and-drop plan calendar (ui/plan_calendar.py), 2026-11-27.

The behaviour (dragging, arrow keys) lives in the component's JavaScript and
needs a browser, so these check what Python owns: the markup each state is
drawn with, escaping, which chips can be dragged, the day list for phones, the
trigger format the component sends back, month stepping, and light/dark.
"""

from __future__ import annotations

import json
import re
from datetime import date

import pytest
from streamlit.testing.v1 import AppTest

from ais_fmd.ui import plan_calendar as cal
from ais_fmd.ui import theme

MONTH = date(2027, 2, 1)
TODAY = date(2027, 2, 10)


def _item(id_, state, day=date(2027, 2, 12), title="GBM", meta="$300 · ~50 people"):
    return cal.CalendarItem(id=id_, date=day, title=title, meta=meta, color="#D6400E", state=state)


def _chip(markup, id_):
    """The first chip drawn for an id (the grid's, before the phone list's)."""
    match = re.search(rf'<div class="pc-chip[^>]*data-id="{re.escape(id_)}".*?</div>', markup, re.S)
    assert match, f"no chip for {id_}"
    return match.group(0)


def test_each_state_gets_its_own_class_and_only_suggestions_get_a_plus():
    markup = cal.build_markup(MONTH, [
        _item("p:1", cal.PLANNED), _item("s:a", cal.SUGGESTED, title="Social"),
        _item("s:b", cal.SUGGESTED_OVER, title="Formal"), _item("c:9", cal.CLUB, title="Club thing"),
    ], today=TODAY)
    assert "pc-chip is-planned" in _chip(markup, "p:1")
    assert "pc-chip is-suggested" in _chip(markup, "s:a") and "is-planned" not in _chip(markup, "s:a")
    assert "is-suggested_over_budget" in _chip(markup, "s:b")
    assert "is-club" in _chip(markup, "c:9")
    assert 'class="pc-pick"' in _chip(markup, "s:a") and 'class="pc-pick"' in _chip(markup, "s:b")
    assert "pc-pick" not in _chip(markup, "p:1") and "pc-pick" not in _chip(markup, "c:9")


def test_ghosts_are_drawn_dashed_and_see_through_but_planned_chips_are_solid():
    css = cal.css()
    ghost = re.search(r"^\.pc-chip\.is-suggested, [^{]*\{([^}]*)\}", css, re.M).group(1)
    assert "dashed" in ghost and "opacity" not in ghost and "var(--c)" not in ghost
    over = re.search(r"^\.pc-chip\.is-suggested_over_budget \{([^}]*)\}", css, re.M).group(1)
    assert "dotted" in over and theme.tokens().WARNING in over and "opacity" not in over
    assert "font-style:italic" in css and "width:24px" in css.split(".pc-pick {")[1].split("}")[0]
    planned = re.search(r"\.pc-chip\.is-planned \{([^}]*)\}", css).group(1)
    assert "dashed" not in planned and "opacity" not in planned


def test_planned_and_suggested_chips_drag_but_club_chips_do_not():
    markup = cal.build_markup(MONTH, [_item("p:1", cal.PLANNED), _item("s:a", cal.SUGGESTED), _item("c:9", cal.CLUB)],
                              today=TODAY)
    assert 'draggable="true"' in _chip(markup, "p:1") and 'draggable="true"' in _chip(markup, "s:a")
    assert "draggable" not in _chip(markup, "c:9") and 'tabindex="-1"' in _chip(markup, "c:9")
    assert 'tabindex="0"' in _chip(markup, "p:1"), "the one roving tab stop"
    assert 'tabindex="-1"' in _chip(markup, "s:a") and 'role="button"' in _chip(markup, "p:1")
    assert 'aria-roledescription="draggable event"' in _chip(markup, "p:1")
    assert 'aria-label="Suggested: GBM, Fri Feb 12, $300 · ~50 people.' in _chip(markup, "s:a")
    assert 'aria-label="Club calendar (read only)' in _chip(markup, "c:9")
    assert 'role="group" aria-label="Friday, February 12"' in markup and "Wednesday, February 10, today" in markup


def test_a_read_only_calendar_has_nothing_to_drag_or_pick():
    markup = cal.build_markup(MONTH, [_item("p:1", cal.PLANNED), _item("s:a", cal.SUGGESTED)], editable=False, today=TODAY)
    body = markup[markup.index("</style>"):]
    assert "draggable" not in body and "pc-pick" not in body and "pc-editable" not in body


def test_titles_meta_and_ids_are_escaped():
    nasty = _item('p:"><script>', cal.PLANNED, title="<img src=x onerror=alert(1)> & Co", meta="<b>$5</b>")
    markup = cal.build_markup(MONTH, [nasty], today=TODAY)
    assert "<img" not in markup and "<script>" not in markup and "<b>$5</b>" not in markup
    assert "&lt;img src=x onerror=alert(1)&gt; &amp; Co" in markup


def test_chips_sit_on_their_day_in_order_and_the_phone_list_repeats_them():
    markup = cal.build_markup(MONTH, [
        _item("c:1", cal.CLUB, title="Aaa club"), _item("s:1", cal.SUGGESTED, title="Mmm"),
        _item("p:1", cal.PLANNED, title="Zzz"), _item("p:2", cal.PLANNED, day=date(2027, 3, 1), title="Next month"),
    ], today=TODAY)
    day = re.search(r'<div class="pc-day" data-date="2027-02-12"[^>]*>.*?(?=<div class="pc-day|<div class="pc-agenda)',
                    markup, re.S).group(0)
    assert day.index("Zzz") < day.index("Mmm") < day.index("Aaa club"), "planned, then ghosts, then the club's"
    agenda = markup[markup.index('<div class="pc-agenda">'):]
    assert "Zzz" in agenda and "Next month" not in agenda
    assert "@media (max-width: 640px)" in markup


def test_today_and_days_outside_the_month_are_marked():
    markup = cal.build_markup(MONTH, [], today=TODAY)
    assert 'class="pc-day today" data-date="2027-02-10"' in markup
    april = cal.build_markup(date(2027, 4, 1), [], today=TODAY)   # April 1st is a Thursday
    assert 'class="pc-day out" data-date="2027-03-31"' in april
    assert "Nothing on this month." in markup


def test_the_stylesheet_follows_light_and_dark(monkeypatch):
    assert theme.LIGHT.CARD in cal.css() and theme.DARK.CARD not in cal.css()
    monkeypatch.setattr(theme, "is_dark", lambda: True)
    assert theme.DARK.CARD in cal.css() and theme.LIGHT.CARD not in cal.css()


@pytest.mark.parametrize("raw, expected", [
    (json.dumps({"type": "move", "id": "p:3", "date": "2027-02-14"}) + "|1700", cal.CalendarEvent("move", "p:3", date(2027, 2, 14))),
    (json.dumps({"type": "open", "id": "s:5|Spring 2027|GBM|1"}) + "|1", cal.CalendarEvent("open", "s:5|Spring 2027|GBM|1")),
    (json.dumps({"type": "pick", "id": "s:x"}) + "|1", cal.CalendarEvent("pick", "s:x")),
    (json.dumps({"type": "add", "date": "2027-02-14"}) + "|1", cal.CalendarEvent("add", None, date(2027, 2, 14))),
])
def test_triggers_parse_even_when_ids_contain_the_stamp_separator(raw, expected):
    assert cal.parse_trigger(raw) == expected


@pytest.mark.parametrize("raw", [
    None, "", "garbage", "{not json}|1", json.dumps({"type": "explode"}) + "|1",
    json.dumps({"type": "move", "id": "p:1"}) + "|1",                       # no date
    json.dumps({"type": "move", "id": "p:1", "date": "tomorrow"}) + "|1",   # bad date
    json.dumps({"type": "open"}) + "|1",                                    # no id
    json.dumps(["move"]) + "|1",
])
def test_malformed_triggers_are_ignored(raw):
    assert cal.parse_trigger(raw) is None


def test_month_stepping_stays_inside_the_semester():
    low, high = date(2027, 1, 5), date(2027, 5, 5)
    assert cal._step(date(2027, 12, 1), 1) == date(2028, 1, 1) and cal._step(date(2027, 1, 1), -1) == date(2026, 12, 1)
    app = AppTest.from_function(_stepping_app, default_timeout=30).run()
    assert not app.exception
    assert app.session_state["cal_month"] == date(2027, 1, 1)
    assert app.button(key="cal_prev").disabled, "can't go before the first month"
    for expected in (date(2027, 2, 1), date(2027, 3, 1), date(2027, 4, 1), date(2027, 5, 1)):
        app.button(key="cal_next").click().run()
        assert app.session_state["cal_month"] == expected
    assert app.button(key="cal_next").disabled and low < high
    app.button(key="cal_today").click().run()
    assert app.session_state["cal_month"] == date(2027, 5, 1), "today (Feb 2030 here) clamps into the semester"


def _stepping_app():
    from datetime import date as d

    from ais_fmd.ui import plan_calendar as c

    c.plan_calendar(d(2027, 1, 1), [c.CalendarItem("p:1", d(2027, 1, 12), "GBM")], key="cal",
                    min_month=d(2027, 1, 5), max_month=d(2027, 5, 5), today=d(2030, 2, 10))


def test_ghosts_are_grey_whatever_the_committee_colour_and_only_planned_chips_keep_it():
    markup = cal.build_markup(MONTH, [_item("p:1", cal.PLANNED), _item("s:a", cal.SUGGESTED), _item("s:b", cal.SUGGESTED_OVER)],
                              today=TODAY)
    muted = theme.tokens().INK_MUTE
    assert "--c:#D6400E" in _chip(markup, "p:1")
    for ghost in ("s:a", "s:b"):
        assert f"--c:{muted}" in _chip(markup, ghost) and "#D6400E" not in _chip(markup, ghost)


def test_the_legend_names_all_four_chip_styles_in_the_current_theme(monkeypatch):
    legend = cal.legend_markup()
    assert all(word in legend for word in ("Planned", "Suggested", "Over budget", "Club calendar"))
    monkeypatch.setattr(theme, "is_dark", lambda: True)
    assert theme.DARK.INK_SOFT in cal.legend_markup() and theme.LIGHT.INK_SOFT not in cal.legend_markup()


def test_no_cost_chips_get_the_amber_dot_and_the_announcement_reaches_the_component():
    item = cal.CalendarItem("s:z", date(2027, 2, 12), "Formal", meta="No cost yet", state=cal.SUGGESTED, warn=True,
                            detail="no cost yet")
    chip = _chip(cal.build_markup(MONTH, [item], today=TODAY), "s:z")
    assert 'class="pc-dot"' in chip and "No cost yet" in chip and "no cost yet" in chip
    assert "ais-plan-live" in cal._JS and "data.announce" in cal._JS and "altKey" in cal._JS
