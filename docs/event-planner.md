# Event planner and charge confirmation (2026-11-27)

Built on Mason's events work (PR 17: the Events calendar, `event_kind`, the
event panel, `planned_events`). Branch `feat/event-planner`.

## What a VP gets

**Events → Plan** (`views/EventPlan.py`). Suggested events for the next
semester, from what their committee actually held and spent before:

- Every past event is grouped by kind (`event_ideas.event_kind`: GBM, Tailgate,
  Passport outing...). Per kind: how many per semester, usual weeks and weekday,
  usual start time and place, typical headcount, and cost: fixed + per head when
  attendance and cost move together, else an average per head
  (`domain/event_recommender.py`).
- Suggestions sit on a drag-and-drop month calendar as grey, dashed ghosts.
  Nothing is planned until the VP picks one. The sidebar has one card per kind
  ("GBM · 8 this semester"). People, $ per person and fixed $ can be edited per
  date, and each card says what its cost is based on.
- The budget bar fills planned events up to a share of the committee's budget
  (default 80%, slider). The rest is wiggle room for charges nobody planned.
  With no budget set for the semester yet, it uses the same season last year
  until the treasurer sets one, and says so.
- Planned events are solid chips. Drag one to another day (or focus it and use
  the arrow keys) to move it. Click one to edit every field, or click an empty
  day to add an event.

**Events → Charges** (`views/EventCharges.py`). One month, week by week:
charges on the left (coloured by the existing categorization), events on the
right, and a line from each charge to its event.

| Line | Meaning |
|---|---|
| Solid | confirmed by a person |
| Dashed | inferred by the rules; fainter the lower the confidence |
| Dotted | only a suggestion, not stored |

A VP confirms a link or disputes it with a reason. A dispute removes the link
and opens a flag in the treasurer's Needs attention queue. A VP never changes a
category or an amount. A charge can be dragged onto an event to link it: a VP
only their own committee's charges onto their own committee's events.
Re-linking a confirmed link is the treasurer's.

Every confirmation feeds the planner: confirmed links count fully in cost
averages, inferred ones at 0.6 × their confidence.

**My Plan** now shows planned events as a summary with "Open the planner".
Its old editor rewrote every row and would have dropped the planner's fields.

## Data

| Table | Change |
|---|---|
| `event_links` | `status` ('confirmed' or 'inferred'), `confidence`, `reason`, `confirmed_by`/`_at`. An inferred write never overwrites an existing link. |
| `planned_events` | times, place, `fixed_cost`, `per_head_cost`, `source` ('suggested' or 'manual'), `suggestion_key`. |
| `event_plan_settings` | share of budget and dismissed suggestions, per committee and semester. |

## The sandbox seed

`scripts/seed_events_sandbox.py`. How to refresh the sources is in
`scripts/fetch_event_sources.md`.

1. **Live ledger, read-only.** Mirrored into the sandbox with
   `scripts/mirror_supabase.py`: 3,110 charges, FA22–FA26. Nothing is written
   to Supabase.
2. **Fold retired budget lines.** 8, 12–16 and 18 are folded into their
   committees, exactly as migration 017 does, in the sandbox only.
3. **Events.** 430 events, FA24–FA26, from the Membership "AIS Event Schedule"
   workbooks in Drive.
4. **Headcounts.** From the sign-in and RSVP Google Forms: counts only. No
   names or emails are stored anywhere (`form_headcounts.json` holds only
   aggregates).
5. **Inferred links.** 134 high-confidence matches, plus 72 lower-confidence
   "Likely" matches (0.35–0.5) for VPs to confirm or dispute.

Coverage is still thin: 22 of 52 GBMs have any linked charge. Cards say when a
cost is based on few events. VP confirmations on the Charges view are how it
improves.

## Before this ships to the live app

- **Migrations.** Run 016 (events), 017 (seven committees — review the
  mapping), 018 (planned events) and 019 (planner) on Supabase. 017 rewrites
  stored categories, so it needs the treasurer's explicit OK. Rehearse on the
  test project first.
- **Supabase backend.** It still stubs every events/planner method
  (`backend.py` returns "unsupported"). They need implementing against 016–019.
- **Sandbox-only quirk.** The sandbox "Signed in as" picker keeps the
  treasurer's email when it switches to a VP, so audit lines from those
  sessions say `treasurer@sandbox.local`.
