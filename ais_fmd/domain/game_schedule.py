"""
The semester's game days, fetched once (2026-12-01).

Tailgates go on home games and watch parties on away games, so the Plan view
needs the real schedule. The treasurer fetches it once at the start of a
semester: ONE Anthropic call that may search the web (Anthropic's server-side
search tool) for the University of Florida Gators football schedule of that
fall, answered as strict JSON. The result is validated here and then saved
(`repositories.save_game_schedule`); nothing is searched again on a page load.

Metering and the kill switch are the categorizer's own, exactly as in
`event_explain`: `settings.llm_enabled()` (always False in the sandbox), the
monthly cap and per-day run limit from the `llm_runs` ledger, `ModelGate` for
the call, and `categorize.llm._model_client` for the client. `fetch_schedule`
never raises; it returns None whenever it cannot get a schedule. Spring has no
football, so it returns [] without a call.

The model is only told the semester. No member, payee or amount is ever sent.
"""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timezone

from .. import settings
from .categorize import llm, metering
from .event_ideas import guess_window

PURPOSE = "schedule"
MAX_OUTPUT_TOKENS = 4000
# Web results are read as input tokens; reserve for them when admitting the call.
SEARCH_ALLOWANCE_CHARS = 60_000
WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}
VENUES = ("home", "away", "neutral")

SYSTEM = (
    "You report a college football schedule as JSON. Use web search to find the University of "
    "Florida Gators football schedule for the season asked about. Answer with ONE JSON array and "
    "nothing else, no prose and no code fence. Each element is an object with exactly these keys: "
    '"date" (YYYY-MM-DD, or null when the date has not been announced), "opponent" (the school '
    'name only, such as "Kentucky"), and "venue" ("home" when played at Ben Hill Griffin '
    'Stadium in Gainesville, "away" when played at the opponent\'s stadium, "neutral" for a neutral '
    "site such as the Florida-Georgia game in Jacksonville or a bowl). Include regular-season games "
    "only. If you cannot find a game, leave it out; never guess a date."
)


def available() -> bool:
    """True when a call could be made (never in the sandbox)."""
    import importlib.util
    try:
        return bool(
            settings.llm_enabled()
            and settings._setting("ANTHROPIC_API_KEY").strip()
            and importlib.util.find_spec("anthropic") is not None
            and metering.price_for(settings.llm_model()) is not None
        )
    except Exception:  # noqa: BLE001
        return False


def is_football_semester(semester: str) -> bool:
    return bool(re.match(r"^\s*fall\s+\d{4}\s*$", semester or "", re.I))


def schedule_prompt(semester: str) -> tuple[str, str]:
    year = re.search(r"\d{4}", semester).group(0)
    user = (f"Season: {year} fall football season (the semester is {semester.strip()}). "
            f"List every University of Florida game in it as the JSON array described.")
    return SYSTEM, user


def _json_arrays(text: str):
    """Every parseable JSON array in `text`, last first (the answer comes after any chatter)."""
    decoder = json.JSONDecoder()
    found = []
    for match in re.finditer(r"\[", text):
        try:
            value, _end = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if isinstance(value, list):
            found.append(value)
    return list(reversed(found))


def _clean_opponent(value: object) -> str:
    text = " ".join(str(value or "").split())
    text = re.sub(r"^(vs\.?|at|@)\s+", "", text, flags=re.I)
    return text[:60]


def parse_schedule(text: str, semester: str) -> list[dict] | None:
    """
    [{date, opponent, venue}] from the model's text, or None when nothing valid is in it.

    Dates must fall inside the semester window (a date outside it, or one that
    is not a real date, becomes "date to be announced" rather than a guess).
    Venues other than home/away/neutral drop the row. One row per opponent.
    """
    window = guess_window(semester)
    if window is None:
        return None
    for array in _json_arrays(text or ""):
        rows: dict[str, dict] = {}
        for item in array:
            if not isinstance(item, dict):
                continue
            opponent = _clean_opponent(item.get("opponent"))
            venue = str(item.get("venue") or "").strip().lower()
            if not opponent or venue not in VENUES:
                continue
            when = None
            raw = item.get("date")
            if isinstance(raw, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw.strip()):
                try:
                    parsed = date.fromisoformat(raw.strip())
                except ValueError:
                    parsed = None
                if parsed is not None and window[0] <= parsed <= window[1]:
                    when = parsed
            rows.setdefault(opponent.lower(), {"date": when, "opponent": opponent, "venue": venue})
        if rows:
            return sorted(rows.values(), key=lambda r: (r["date"] is None, r["date"] or date.max, r["opponent"]))
    return None


def _admit(system: str, user: str, backend, actor: str, now: datetime):
    """(gate, run_opened) or (None, False); one call, one row."""
    plan = metering.RunPlan(PURPOSE, rows=1, calls=1,
                            prompt_chars_per_call=len(system) + len(user) + SEARCH_ALLOWANCE_CHARS)
    if PURPOSE in metering.PURPOSES:
        gate = metering.open_run(backend, plan, actor, now=now).gate
        return gate, gate is not None
    return None, False


def _ask(client, gate, system: str, user: str) -> str:
    refusal = gate.admit(len(system) + len(user) + SEARCH_ALLOWANCE_CHARS)
    if refusal:
        raise llm.ModelRefused(refusal)
    left = gate.seconds_left()
    response = client.messages.create(
        timeout=120.0 if left is None else max(1.0, min(120.0, left)),
        model=gate.model,
        max_tokens=min(gate.max_output_tokens, MAX_OUTPUT_TOKENS),
        system=system,
        tools=[dict(WEB_SEARCH_TOOL)],
        messages=[{"role": "user", "content": user}],
    )
    gate.record(getattr(response, "usage", None))
    if response.stop_reason == "refusal":
        raise llm.ModelRefused("The model's safety classifier declined this request.")
    if response.stop_reason == "max_tokens":
        raise llm.ModelRefused("The reply was cut off at the output limit, so it is not used.")
    return "\n".join(b.text for b in response.content if getattr(b, "type", "") == "text" and getattr(b, "text", ""))


def fetch_schedule(semester: str, *, actor: str, backend=None, gate=None, client=None,
                   now: datetime | None = None) -> list[dict] | None:
    """
    The semester's UF football games as [{date (date | None = TBA), opponent, venue}].

    [] for a semester with no football (Spring, Summer) without any call.
    None whenever the model is unavailable (sandbox, no key, off, over a cap, no
    ledger), fails, or returns nothing usable. `gate` / `client` are for tests.
    """
    run_opened = False
    try:
        if not is_football_semester(semester):
            return []
        system, user = schedule_prompt(semester)
        now = now or datetime.now(timezone.utc)
        if gate is None:
            if backend is None:
                return None
            gate, run_opened = _admit(system, user, backend, actor, now)
            if gate is None:
                return None
        if client is None:
            client, _why = llm._model_client("fetch the game schedule", gate=gate, disabled="")
            if client is None:
                return None
        failed, error, rows = False, None, None
        try:
            rows = parse_schedule(_ask(client, gate, system, user), semester)
        except Exception as exc:  # noqa: BLE001 - refused, cut off, network: all mean "no schedule"
            failed, error = True, f"{type(exc).__name__}: {exc}"
        finally:
            if run_opened:
                try:
                    metering.close_run(backend, gate, failed=failed, error=error)
                except Exception:  # noqa: BLE001
                    pass
        return rows
    except Exception:  # noqa: BLE001 - this button must never break the page
        return None
