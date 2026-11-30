"""
"Explain this suggestion" for the Events -> Plan view (council #13).

A VP taps a card and gets two or three plain sentences on why it was
suggested. The model is only ever shown NUMBERS: the kind of event, how often it
happened, how many people came, the cost range, the "when" phrase and the
target semester. Never an individual past event's title, a person, a memo, a
payee or a location. It does no arithmetic that matters and decides nothing: the
card's figures come from `event_recommender`, and an answer that mentions any
number the prompt did not contain is thrown away.

Metering and the kill switch are the categorizer's own: `settings.llm_enabled()`
(always False in the sandbox), the monthly cap and per-day run limit read from
the `llm_runs` ledger, `ModelGate` for the call itself, and the lazily imported
Anthropic client built by `categorize.llm._model_client`. No ledger or no
`ANTHROPIC_API_KEY` means no call. `explain` never raises; it returns None.

If `"explain"` is listed in `metering.PURPOSES` the call is recorded as its own
run in the ledger (`open_run` / `close_run`). Until it is, the call is admitted
here against the same monthly cap and day limit, with a one-call gate, and
nothing is written to the ledger.
"""

from __future__ import annotations

import importlib.util
import json
import re
from datetime import datetime, timezone

from .. import settings
from .categorize import llm, metering
from .event_recommender import Recommendation

PURPOSE = "explain"
MAX_OUTPUT_TOKENS = 4000          # thinking included; the answer itself is ~100 tokens
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")

SYSTEM = (
    "You explain, in plain language for a college student who plans events for a club, why a "
    "suggested event is on their semester plan. Use two or three short sentences. Use ONLY the "
    "facts and numbers in the message: do not add, round, convert, sum or estimate any number, "
    "and do not write a number that is not in the message. Do not name people or places, do not "
    "advise on budgets beyond what the message says, and say plainly when the cost is a rough "
    "guess or not known. No headings, no lists, no jargon."
)
_SCHEMA = {
    "type": "object",
    "properties": {"explanation": {"type": "string"}},
    "required": ["explanation"],
    "additionalProperties": False,
}


def available() -> bool:
    """True when a call could be made: model on, a key set, the package installed (never in the sandbox)."""
    try:
        return bool(
            settings.llm_enabled()
            and settings._setting("ANTHROPIC_API_KEY").strip()
            and importlib.util.find_spec("anthropic") is not None
            and metering.price_for(settings.llm_model()) is not None
        )
    except Exception:  # noqa: BLE001 - a question about availability never fails
        return False


def _money(value: float) -> str:
    return f"${value:,.0f}"


def explain_prompt(rec: Recommendation) -> tuple[str, str]:
    """(system, user). The user text carries only the card's kind, counts, cost range and when."""
    p = rec.profile
    lines = [f"Suggested event kind: {rec.kind}", f"Semester being planned: {rec.semester}"]
    if rec.when_text:
        lines.append(f"When it usually happens: {rec.when_text}")
    if p is not None:
        lines.append(f"Times it was held before: {p.occurrences}, across {p.semesters_seen} semester(s)")
        lines.append(f"How reliably it happens: {p.happens_level}")
    if rec.expected_attendance:
        lines.append(f"Typical attendance: about {rec.expected_attendance} people")
    if p is not None and p.costed_events:
        lines.append(f"Past events with spending on record: {p.costed_events} "
                     f"({p.headcount_events} of them with a headcount)")
        if p.cost_low is not None and p.cost_high is not None:
            lines.append(f"Usual cost range per event: {_money(p.cost_low)} to {_money(p.cost_high)}")
        lines.append(f"Estimated cost for this card: {_money(rec.estimated_cost)}")
        lines.append(f"How far to trust the cost: {p.cost_level}")
        if p.check_reason:
            lines.append(f"Warning on the cost: {p.check_reason}")
    elif p is not None:
        lines.append("Cost: no spending is linked to past events of this kind, so the cost is not known")
    return SYSTEM, "\n".join(lines)


def _numbers(text: str) -> set[str]:
    return {m.group(0).replace(",", "").rstrip(".") for m in _NUMBER.finditer(text)}


def numbers_ok(answer: str, prompt_text: str) -> bool:
    """Every number in `answer` appears in `prompt_text` (so the model invented none)."""
    return _numbers(answer) <= _numbers(prompt_text)


def _admit(system: str, user: str, backend, actor: str, now: datetime):
    """(gate, opened_run) or (None, False). Mirrors metering.open_run for a one-call, one-row run."""
    plan = metering.RunPlan(PURPOSE, rows=1, calls=1, prompt_chars_per_call=len(system) + len(user))
    if PURPOSE in metering.PURPOSES:
        gate = metering.open_run(backend, plan, actor, now=now).gate
        return gate, gate is not None
    model = settings.llm_model()
    if not settings.llm_enabled() or metering.price_for(model) is None:
        return None, False
    runs = backend.fetch_llm_runs()                       # no ledger, no call
    max_output = min(settings.llm_max_output_tokens(), MAX_OUTPUT_TOKENS)
    reserve = metering.worst_case_call_usd(model, plan.prompt_chars_per_call, max_output)
    if metering.spent_this_month(runs, now) + reserve > settings.llm_monthly_cap_usd():
        return None, False
    if metering.runs_today(runs, now) >= settings.llm_max_runs_per_day():
        return None, False
    import time
    gate = metering.ModelGate(model=model, budget_usd=reserve, max_calls=1, max_output_tokens=max_output,
                              deadline=time.monotonic() + settings.llm_run_deadline_seconds())
    return gate, False


def explain(rec: Recommendation, *, actor: str, backend=None, gate=None, client=None,
            now: datetime | None = None) -> str | None:
    """
    Two or three plain sentences on why `rec` was suggested, or None.

    None whenever the model is unavailable (sandbox, no key, switched off, over a
    cap, no ledger), refuses, fails, or says a number that was not in the prompt.
    `gate` / `client` are for tests: they stand in for the metering and the
    Anthropic client.
    """
    run_opened = False
    try:
        system, user = explain_prompt(rec)
        now = now or datetime.now(timezone.utc)
        if gate is None:
            if backend is None:
                return None
            gate, run_opened = _admit(system, user, backend, actor, now)
            if gate is None:
                return None
        if client is None:
            client, _why = llm._model_client("explain a suggestion", gate=gate, disabled="")
            if client is None:
                return None
        failed, error, answer = False, None, None
        try:
            payload = llm._call_model(client, gate, system=system, user=user, schema=_SCHEMA, cache_system=False)
            answer = " ".join(str(json.loads(payload).get("explanation", "")).split())
        except Exception as exc:  # noqa: BLE001 - refused, cut off, bad JSON, network: all mean "no answer"
            failed, error = True, f"{type(exc).__name__}: {exc}"
        finally:
            if run_opened:
                try:
                    metering.close_run(backend, gate, failed=failed, error=error)
                except Exception:  # noqa: BLE001
                    pass
        if not answer or not numbers_ok(answer, user):
            return None
        return answer
    except Exception:  # noqa: BLE001 - this button must never break the page
        return None
