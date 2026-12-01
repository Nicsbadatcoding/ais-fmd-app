"""
"N charges need you" (2026-11-27, council review #11).

A VP's committee charges whose event link the rules inferred but nobody has
confirmed. Shown on My Committee and My Plan with a button to the Charges
view, so confirming isn't something a VP has to remember to go looking for.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from streamlit.errors import StreamlitAPIException

from ais_fmd.config import vp_committees
from ais_fmd.data import repositories as repo
from ais_fmd.domain.money import format_currency


def waiting(committee_id: int | None, transactions: pd.DataFrame) -> tuple[int, float]:
    """(count, dollars) of this committee's charges with an inferred, unconfirmed event link."""
    if committee_id is None or transactions is None or transactions.empty:
        return 0, 0.0
    try:
        links = repo.load_event_links()
    except Exception:  # noqa: BLE001 - a backend without events has nothing waiting
        return 0, 0.0
    if links is None or links.empty or "status" not in links:
        return 0, 0.0
    inferred = links.loc[links["status"] == "inferred", "transaction_id"]
    lines = set(vp_committees.budget_ids_for(committee_id))
    mine = transactions[pd.to_numeric(transactions["budget_category"], errors="coerce").isin(lines)]
    hit = mine[mine["transactionid"].isin(inferred)]
    spent = -pd.to_numeric(hit["amount"], errors="coerce").clip(upper=0).sum()
    return len(hit), float(spent)


def banner(committee_id: int | None, transactions: pd.DataFrame, *, key: str) -> None:
    """One line and a Review button; draws nothing when nothing is waiting."""
    count, dollars = waiting(committee_id, transactions)
    if not count:
        return
    text, action = st.columns([4, 1], vertical_alignment="center")
    noun = "charge needs" if count == 1 else "charges need"
    text.markdown(
        f"**{count} {noun} you.** The app matched them to an event; "
        f"confirm or correct the match ({format_currency(dollars).replace('$', chr(92) + '$')})."
    )
    if action.button("Review", key=key, icon=":material/link:", width="stretch"):
        st.session_state["events_hub"] = "Charges"
        try:
            st.switch_page("ais_fmd/views/EventsHub.py")
        except StreamlitAPIException:
            st.caption("Open Events, then Charges, from the menu.")
