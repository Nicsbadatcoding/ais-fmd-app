"""The once-a-semester game-day fetch (domain/game_schedule.py): parsing, validation, no network."""

from __future__ import annotations

import types
from datetime import date

from ais_fmd.domain import game_schedule as gs
from ais_fmd.domain.categorize import metering

GOOD = ('Here you go: [{"date": "2027-09-04", "opponent": "South Alabama", "venue": "home"},'
        '{"date": null, "opponent": "vs. Kentucky", "venue": "home"},'
        '{"date": "2027-10-30", "opponent": "Georgia", "venue": "neutral"},'
        '{"date": "2027-10-09", "opponent": "at Tennessee", "venue": "AWAY"},'
        '{"date": "2028-01-02", "opponent": "Bowl", "venue": "neutral"},'
        '{"date": "2027-11-27", "opponent": "Florida State", "venue": "mars"}]')


class FakeClient:
    def __init__(self, text=GOOD, stop_reason="end_turn", raises=None):
        self.calls = []
        self.messages = types.SimpleNamespace(create=self._create)
        self._text, self._stop, self._raises = text, stop_reason, raises

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._raises:
            raise self._raises
        blocks = [types.SimpleNamespace(type="server_tool_use", name="web_search"),
                  types.SimpleNamespace(type="text", text=self._text)]
        usage = types.SimpleNamespace(input_tokens=2000, output_tokens=300,
                                      cache_read_input_tokens=0, cache_creation_input_tokens=0)
        return types.SimpleNamespace(content=blocks, stop_reason=self._stop, usage=usage)


def _gate():
    return metering.ModelGate(model="claude-haiku-5-5", budget_usd=0.5, max_calls=1, max_output_tokens=4000)


def test_parse_validates_dates_venues_and_names():
    rows = gs.parse_schedule(GOOD, "Fall 2027")
    by = {r["opponent"]: r for r in rows}
    assert set(by) == {"South Alabama", "Kentucky", "Georgia", "Tennessee", "Bowl"}   # "mars" venue dropped
    assert by["South Alabama"]["date"] == date(2027, 9, 4) and by["Tennessee"]["venue"] == "away"
    assert by["Kentucky"]["date"] is None            # TBA
    assert by["Bowl"]["date"] is None                # outside the semester window: not a guessed date
    assert rows[-1]["date"] is None                  # TBA games last
    assert gs.parse_schedule("no json here", "Fall 2027") is None


def test_fetch_makes_one_call_with_web_search_and_returns_rows():
    client = FakeClient()
    rows = gs.fetch_schedule("Fall 2027", actor="t@x", gate=_gate(), client=client)
    assert len(rows) == 5 and len(client.calls) == 1
    assert client.calls[0]["tools"][0]["type"] == "web_search_20250305"
    assert client.calls[0]["tools"][0]["max_uses"] == 3
    assert "2027" in client.calls[0]["messages"][0]["content"]


def test_spring_has_no_games_and_makes_no_call():
    client = FakeClient()
    assert gs.fetch_schedule("Spring 2027", actor="t@x", gate=_gate(), client=client) == []
    assert not client.calls


def test_unavailable_or_failing_model_returns_none_never_raises():
    assert gs.fetch_schedule("Fall 2027", actor="t@x") is None                      # no backend, no gate
    assert gs.fetch_schedule("Fall 2027", actor="t@x", backend=object()) is None     # sandbox: no ledger, no key
    assert gs.fetch_schedule("Fall 2027", actor="t@x", gate=_gate(), client=FakeClient(raises=RuntimeError("x"))) is None
    assert gs.fetch_schedule("Fall 2027", actor="t@x", gate=_gate(), client=FakeClient(stop_reason="max_tokens")) is None
    assert gs.fetch_schedule("Fall 2027", actor="t@x", gate=_gate(), client=FakeClient(text="[]")) is None


def test_schedule_is_a_metered_purpose():
    assert "schedule" in metering.PURPOSES


def test_game_schedule_round_trips_and_replaces_the_semester(tmp_path):
    from ais_fmd.data.sqlite_backend import SqliteBackend
    backend = SqliteBackend(tmp_path / "t.db")
    rows = [{"game_date": "2027-09-04", "opponent": "South Alabama", "venue": "home", "source": "ai"},
            {"game_date": None, "opponent": "LSU", "venue": "home", "source": "ai"}]
    assert backend.save_game_schedule("Fall 2027", rows, "t@x").updated == 2
    got = backend.fetch_game_schedule("Fall 2027")
    assert list(got["opponent"]) == ["South Alabama", "LSU"] and got["game_date"].isna().tolist() == [False, True]
    assert backend.save_game_schedule("Fall 2027", rows[:1], "t@x").updated == 1
    assert len(backend.fetch_game_schedule("Fall 2027")) == 1 and backend.fetch_game_schedule("Fall 2026").empty
    assert backend.save_game_schedule("Fall 2027", [{"opponent": "X", "venue": "moon"}], "t@x").error


def test_idea_list_is_read_from_the_membership_workbook_and_stored(tmp_path):
    import sys
    from pathlib import Path

    import openpyxl
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import seed_events_sandbox as seed
    from ais_fmd.data.sqlite_backend import SqliteBackend
    folder = tmp_path / "schedules"
    folder.mkdir()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Fall Idea List"
    ws.append([None, "Fall 2026 Ideation List"])
    ws.append(["have we done this", "Doing?", "Idea", None, None, None, None, "Value", "Cost"])
    ws.append([False, None, "Bowling"])
    ws.append([True, None, "Semi-Formal"])
    wb.save(folder / "membership_2026-2027.xlsx")
    ideas = seed.read_idea_list(folder)
    assert [(i["idea"], i["done"]) for i in ideas] == [("Bowling", False), ("Semi-Formal", True)]
    backend = SqliteBackend(tmp_path / "t.db")
    backend.replace_event_ideas(5, "Fall", ideas, "t")
    assert backend.fetch_event_ideas(5, "Fall")["done"].tolist() == [0, 1]
