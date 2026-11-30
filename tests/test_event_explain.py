"""
"Explain this suggestion": the prompt carries numbers only, the call goes through
the categorizer's metering, and anything unavailable, refused or inventive comes
back as None. A fake client stands in for Anthropic; nothing here touches the network.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from ais_fmd import settings
from ais_fmd.domain import event_explain as ex
from ais_fmd.domain import event_recommender as er
from ais_fmd.domain.categorize import metering

SPRING = (date(2027, 1, 11), date(2027, 5, 5))


def _rec(title="Secret Speaker Night: Jane Doe", location="Reitz Union Ballroom"):
    events, txns, links = [], [], []
    for i in range(5):
        day = date(2025, 9, 3) + timedelta(days=7 * i)
        events.append({"event_id": i + 1, "event_date": day.isoformat(), "title": title, "start_time": "18:30",
                       "location": location, "committee_id": 5, "attendance": 40 + i, "term_id": None})
        txns.append({"transactionid": i + 1, "transaction_date": day.isoformat(), "amount": -(100 + 10 * i),
                     "budget_category": 5})
        links.append({"transaction_id": i + 1, "event_id": i + 1, "status": "confirmed", "confidence": None})
    profiles = er.build_profiles(pd.DataFrame(events), pd.DataFrame(links), pd.DataFrame(txns), pd.DataFrame(),
                                 5, today=date(2026, 11, 27))
    return er.recommend(profiles, "Fall 2027", (date(2027, 8, 23), date(2027, 12, 10)), any_season=True)[0]


class FakeClient:
    def __init__(self, text=None, stop_reason="end_turn", raises=None):
        self.calls = []
        self.messages = self
        self._text, self._stop, self._raises = text, stop_reason, raises

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._raises:
            raise self._raises
        return SimpleNamespace(
            stop_reason=self._stop,
            content=[SimpleNamespace(type="text", text=self._text)],
            usage=SimpleNamespace(input_tokens=300, output_tokens=60))


def _gate():
    return metering.ModelGate(model="claude-haiku-5-5", budget_usd=0.05, max_calls=1, max_output_tokens=4000)


def _answer(text):
    return json.dumps({"explanation": text})


def test_prompt_has_numbers_and_kind_but_no_titles_places_or_names():
    rec = _rec()
    system, user = ex.explain_prompt(rec)
    assert rec.kind in user and "Fall 2027" in user and "5, across" in user
    for leaked in ("Jane", "Doe", "Reitz", "Ballroom"):
        assert leaked not in user and leaked not in system
    assert "$" in user and "about 42 people" in user


def test_a_good_answer_comes_back_and_the_call_is_metered():
    rec = _rec()
    gate = _gate()
    client = FakeClient(_answer("It has run 5 times over 1 semester, usually about 42 people."))
    got = ex.explain(rec, actor="vp", gate=gate, client=client)
    assert got == "It has run 5 times over 1 semester, usually about 42 people."
    assert gate.calls == 1 and gate.input_tokens == 300 and gate.spent_usd > 0
    sent = client.calls[0]
    assert sent["model"] == "claude-haiku-5-5" and sent["max_tokens"] == 4000


def test_an_answer_with_an_invented_number_is_dropped():
    rec = _rec()
    assert ex.explain(rec, actor="vp", gate=_gate(),
                      client=FakeClient(_answer("It usually costs $999 for 42 people."))) is None


def test_refusal_cutoff_bad_json_and_errors_return_none():
    rec = _rec()
    for client in (FakeClient(_answer("fine"), stop_reason="refusal"),
                   FakeClient(_answer("fine"), stop_reason="max_tokens"),
                   FakeClient("not json"),
                   FakeClient(raises=RuntimeError("network down"))):
        assert ex.explain(rec, actor="vp", gate=_gate(), client=client) is None


def test_a_gate_that_says_no_means_no_call():
    rec = _rec()
    gate = _gate()
    gate.calls = gate.max_calls
    client = FakeClient(_answer("ok"))
    assert ex.explain(rec, actor="vp", gate=gate, client=client) is None and not client.calls


def test_unavailable_in_the_sandbox_without_a_key_and_without_a_ledger(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("AIS_FMD_LLM_ENABLED", "0")
    rec = _rec()
    assert ex.available() is False
    assert ex.explain(rec, actor="vp") is None                         # no backend: no ledger, no call
    ledger = SimpleNamespace(fetch_llm_runs=lambda: pd.DataFrame(columns=["started_at", "cost_usd", "reserved_usd", "status"]))
    assert ex.explain(rec, actor="vp", backend=ledger) is None         # model switched off


def test_the_monthly_cap_stops_the_call(monkeypatch):
    monkeypatch.setattr(settings, "llm_enabled", lambda: True)
    monkeypatch.setattr(settings, "llm_monthly_cap_usd", lambda: 0.0)
    rec = _rec()
    ledger = SimpleNamespace(fetch_llm_runs=lambda: pd.DataFrame(columns=["started_at", "cost_usd", "reserved_usd", "status"]))
    client = FakeClient(_answer("ok"))
    assert ex.explain(rec, actor="vp", backend=ledger, client=client) is None and not client.calls


def test_admitted_through_the_ledger_when_under_the_caps(monkeypatch):
    monkeypatch.setattr(settings, "llm_enabled", lambda: True)
    rec = _rec()
    ledger = SimpleNamespace(fetch_llm_runs=lambda: pd.DataFrame(columns=["started_at", "cost_usd", "reserved_usd", "status"]))
    client = FakeClient(_answer("It has run 5 times, usually about 42 people."))
    if ex.PURPOSE in metering.PURPOSES:
        pytest.skip("explain is a ledger purpose: covered by the model-run tests")
    assert ex.explain(rec, actor="vp", backend=ledger, client=client) == "It has run 5 times, usually about 42 people."
    assert len(client.calls) == 1


def test_numbers_ok_ignores_commas_and_trailing_periods():
    assert ex.numbers_ok("Costs $1,200.", "range $1200 to $1,500")
    assert not ex.numbers_ok("Costs $13.", "range $1,300")
