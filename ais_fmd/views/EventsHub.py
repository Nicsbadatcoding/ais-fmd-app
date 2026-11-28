"""
Events hub (2026-11-27): the club calendar, a VP's event plan, and the charges
that paid for events, under one navigation entry.

  Calendar  Events.py       what happened when, who came, what it cost
  Plan      EventPlan.py    recommendations from past events, dragged onto next
                            semester's calendar and fitted to the budget
  Charges   EventCharges.py each charge drawn to the event it paid for, for a VP
                            to confirm or dispute

Plan and Charges are for officers and up: a member has no committee money to
plan or confirm. Each view stays its own file and runs alone (shell.hub).
"""

from __future__ import annotations

from ais_fmd import auth
from ais_fmd.ui import shell

# Every view below gates itself too; this is the floor for the nav entry.
auth.require(auth.Role.MEMBER)

shell.hub(
    "events_hub",
    [
        ("Calendar", "Events.py", auth.Role.MEMBER),
        ("Plan", "EventPlan.py", auth.Role.OFFICER),
        ("Charges", "EventCharges.py", auth.Role.OFFICER),
    ],
)
