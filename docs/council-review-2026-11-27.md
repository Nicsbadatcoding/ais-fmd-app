# Council review: Events Plan, Charges and Calendar (2026-11-27)

Six reviewers looked at the new event functions:

- the Membership VP (persona);
- the Treasurer (persona);
- an interaction and visual designer;
- an accessibility and mobile specialist;
- a human-AI trust and data-quality reviewer;
- a researcher (sources at the end).

The VP reviewer walked the live app. The others worked from code, a read-only
run of the recommender, and token contrast maths, because the browser's tab
limit was taken by the polish agents. Below, findings raised by several
reviewers are merged and ranked by how much they hurt the person using the
page.

## What everyone agreed to keep

- **Ghosts until picked.** Suggestions are ghosts until a VP picks one, and
  nothing is planned behind their back.
- **The Charges idea.** Charges on the left, events on the right, a line
  between them, and "0 of 13 confirmed · 13 need you" with the Needs review
  filter.
- **Confirmed and inferred are never mixed in totals.** A dispute takes a
  reason, goes to the treasurer, and never changes a category or amount.
- **Reasons, editable costs, and keyboard alternatives.** The plain-language
  reason on each suggestion, the editable People / $ per person / Fixed $
  fields, keyboard moves, and the phone fallbacks (agenda list, charge list).

## The problems, ranked

### 1. Plan opens on a finance dashboard, not on the job

*VP, designer, treasurer.*

The first screen is an assumed-budget input, a slider and six equal KPI
numbers ("Still to plan $10", "Suggestions that fit $1,125"). The calendar and
suggestions start below the fold, and nothing says what the page wants.

- **Lead with one sentence:** "We suggested Spring 2027 from past semesters.
  Add, move or skip each event. $3,185 of your $4,320 planned."
- **One labelled bar:** "Planned $3,185 · Room to add $1,135 · Keep free
  $1,080", with a labelled target tick.
- **Budget settings in a closed expander:** the budget to plan against and
  the share of budget.
- **Mark assumptions on the figures themselves:** "Budget (assumed from
  Spring 2026)".

### 2. Ghost suggestions are the faintest thing on the page

*Designer, accessibility, VP.*

Grey text at 0.72 opacity on grey is about 2.2:1 contrast. Over-budget ghosts
at 0.45 are about 1.6:1. The "+" that adds one is 18px.

- Fade nothing. Use full-strength muted ink, a dashed border and an italic
  title.
- Make the "+" a 24px accent-outlined circle, the only accent on a ghost.
- Over budget: a dotted warning border plus the words "Over budget".

### 3. Cost numbers can't be trusted yet

*AI-trust, VP.*

- **$0 for unknown costs.** "$0" shows for events with no spending history
  (Formal, ~81 people), so totals look cheaper than they are.
- **Thin per-head figures.** GBM's "$4.56 a head from 20 costed events" rests
  on 2 events that have a headcount.
- **One-payment estimates.** Brunch's $760 is one reimbursement, probably a
  lump sum.
- **Overstated confidence.** "Confidence" is never shown, and it mixes "will
  this happen" with "is the cost right".

Fixes:

- Show "No cost yet" instead of $0, and leave those events out of the bar,
  with a note ("6 events have no cost yet, so the total is low").
- Show a range ("usually $150–$420") alongside the estimate, and count
  honestly ("from 2 events with a headcount; 20 had spending").
- Add a "Check this" pill when a figure rests on one payment or is far from
  normal.
- Replace confidence with two plain lines:
  - **Happens:** reliable, occasional, or rare.
  - **Cost:** solid, rough, or not known.
- Add an evidence list of the past events behind each card.
- "Add all that fit" leaves out no-cost and check-this rows and says so.

### 4. Suggestion text has bugs and jargon

*VP, AI-trust.*

- **"nan" as a place.** About a dozen cards show it.
- **Weeks of the term.** "Usually week 14" means nothing to a student.
- **Weekday contradictions.** "Mon Mar 22 … usually Sunday": dates were
  shifted off their weekday to dodge clashes.
- **Implausible times.** "Bonfire … 8:00 AM".
- **Out-of-season suggestions.** A Halloween party suggested in March.
- **Treasurer-speak.** "Costed events", "linked spending", "floor".

Fixes:

- Plain "when": "usually Wednesdays around 6:30 PM, about 8 a semester".
- Only show a time when most past events agree.
- Keep the weekday when avoiding clashes: move a week, not a day.
- Suggest a kind only in the season it was held.
- Hide empty places.

### 5. Picked events still say "suggested"; the sidebar hides the add button

*VP, designer.*

- **Picked events still say "suggested".** The plan list shows
  "GBM #1 · suggested" for events the VP already added.
- **Single cards have no Add.** On a single-event card, Add only appears
  after opening an expander.
- **Suggestions sink at narrower widths.** At about 1024px they fall about
  three screens down, under the calendar and the plan list.

Fixes:

- Mark a picked event "from suggestions" instead.
- Give every card Add and Skip on its face.
- Group the sidebar:
  - **Staples (held 5+ times):** open.
  - **Occasional:** closed.
  - **Tried once or twice:** closed, and not bulk-addable.
- Keep the sidebar sticky. Below about 1100px, use tabs:
  Calendar | Suggestions (n).

### 6. Moving things gives weak feedback and no undo

*Designer, accessibility, research.*

- **Nothing confirms a ghost move.** Dragging a ghost changes only its
  pending date, with no message.
- **Arrow keys save moves.** Plain arrow keys move and save an event, so one
  stray key changes the plan.
- **Nothing is announced.** Screen readers hear nothing, and chips have no
  accessible name.

Fixes:

- A toast on every move, and an "Undo last change" button.
- A hint above the calendar: "Drag to move · click to edit · + to add".
- Arrows move focus, Alt+Arrow moves the event.
- Chips get names that lead with their state: "Suggested: GBM, Tue Jan 13,
  $378".
- A polite live region announces results.
- Focus returns after a dialog closes.
- In the edit dialog: a Cancel button, and "Delete?" asks first.

### 7. Charges: confirming takes a dialog per charge; the encoding is overloaded

*Designer, VP, AI-trust, accessibility.*

- **No quick confirm.** Every Confirm needs a dialog.
- **Two vocabularies for one idea.** "Inferred 55%", "Suggested · Low" and
  "(55% sure)": the score is a heuristic, not a probability.
- **Too many cues at once.** Lines carry colour, dash and opacity together,
  faint lines fail 3:1, and lines bunch into one ribbon.
- **Plurals.** Headers read "0 charge(s)".

Fixes:

- A one-click ✓ Confirm on each inferred charge box.
- One scale everywhere: Strong match, Probable, Weak guess. Drop "% sure".
- Lines:
  - weight and dash for certainty, no fading;
  - fanned endpoints;
  - a small legend with line samples.
- Collapse empty weeks to one line, and fix the plurals.
- Dialog:
  - Confirm is primary; "Not this event" replaces "Dispute…";
  - the raw bank text sits behind "Show bank text";
  - a plain why: "Paid the day after Semi-formal, already in your
    committee";
  - up to two other nearby events, so the ambiguity shows.

### 8. Bulk confirm can quietly corrupt the cost history

*Treasurer, AI-trust, research.*

"Confirm all inferred" includes the weak "Likely" tier and shows no dollars.
For the treasurer viewing all committees, it confirms everyone's links at
once.

- The bulk action covers Strong and Probable only.
- Its label states the scope: "Confirm 14 strong matches · $1,820 ·
  Membership".
- Weak guesses are reviewed one by one.
- One bulk audit line is written, and the last action stays shown with Undo.

### 9. Disputes reach the treasurer as the wrong question, and can come back

*Treasurer.*

- **Wrong verdicts.** An event dispute lands in the "This isn't ours" queue,
  whose verdicts are about committees. None of them is "restore the link",
  "link to another event", or "leave it unlinked".
- **Disputed links return.** The disputed pair reappears as a suggestion.

Fixes:

- Give event disputes their own card with those three verdicts and an "Open
  in Charges" button.
- Remember disputed pairs, so suggestions and inference never offer them
  again.
- Show dispute history in the charge dialog.
- The treasurer's Unlink takes an optional reason.

### 10. Dollars, not just counts; one cross-committee picture for the treasurer

*Treasurer.*

- **Charges header.** Show the month as Confirmed $ · Not yet confirmed $ ·
  Suggested $ · Not on an event $.
- **Treasurer strip.** One row per committee: confirmed $, unconfirmed $,
  oldest unconfirmed, plan vs budget. Clicking a row filters.
- **Calendar event panel.** "Planned $X · Spent $Y confirmed".
- **One money rule.** Whole dollars for totals, cents for single charges.
- **One set of status words** across Plan, Charges and Calendar.

### 11. It doesn't feel like one journey

*VP, designer.*

- **Two budgets for one semester.** My Plan shows a "rough estimate $7,294"
  while the planner uses $5,400.
- **Two planning models.** My Plan still carries the category editor next to
  the event plan.
- **Sources before the calendar.** The Calendar opens on data-source cards
  ("Google Calendar: preview", "Synced from … xlsx").
- **No nudge.** Nothing tells a VP that 13 charges need them.

Fixes:

- **One budget source.** My Plan uses the same budget and bar as the planner.
- **Name both plans.** "Events $3,185 · Everything else $0".
- **Rows link back.** Each My Plan event row opens the planner.
- **Sources out of the way.** Source cards go in an expander, treasurer-first.
- **A nudge.** "13 November charges need an event · Review" on My Committee
  and My Plan.
- **The same chip everywhere:** solid = real, dashed = not yet.
- **The same date format everywhere:** "Wed Nov 5".

### 12. Speed and polish

*Research, designer.*

- **Full-page dimming.** Every drag or confirm reruns and dims the whole page
  for seconds. Wrap the planner (calendar, sidebar and budget) and the charge
  map in `st.fragment`, so an action reruns only that part.
- **Motion.** A short pulse on a newly planned chip. Respect reduced motion.

### 13. Where AI helps, and where it must not

*AI-trust, research.*

- **Good uses:**
  - an "Explain this suggestion" button that sends Haiku the numbers only
    (no names, no memos), metered under the existing spend ceilings;
  - later, ranking candidate events for charges the rules left unlinked,
    shown as a "Weak guess";
  - a semester-plan summary for the treasurer.
- **Never:**
  - computing costs, budgets or confidence;
  - confirming anything;
  - seeing a payee name.

## Not part of this pass (noted)

- **Sandbox identity.** The "Signed in as" identity is lost when a page URL is
  typed, which falls back to the treasurer. This is sandbox-only; real sign-in
  is Google.
- **Two planning models.** Whether My Plan's category plan and the event plan
  should merge is a product decision for the treasurer and VPs.
- **Cold-start committees.** Five of seven committees have no event history.
  The council suggested "Copy another committee's plan as a starting point".
  It is listed, not built.

## Sources (from the research member)

- **AI suggestions:**
  - Microsoft HAX Toolkit, "Support efficient dismissal" and the Guidelines
    for Human-AI Interaction (Amershi et al., CHI 2019).
  - Google PAIR People + AI Guidebook, chapters "Explainability + Trust" and
    "Feedback + Control".
- **Accessibility and loading:**
  - W3C, Understanding WCAG 2.2 SC 2.5.7 Dragging Movements.
  - Carbon Design System, loading pattern.
- **Reconciliation:** Xero reconciliation pattern (one best match, "OK",
  Find & Match); Workday AI bank reconciliation (explanations and
  alternatives).
- **Streamlit:** docs for fragments, `st.dialog`, `st.dataframe` /
  `column_config`, and the 2026 release notes (custom components v2,
  event-loss fixes).
- **Keeping AI out of the arithmetic:** several practitioner posts on keeping
  LLMs out of financial maths.
