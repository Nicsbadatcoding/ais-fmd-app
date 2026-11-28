# Visual pass, 2026-11-27: brief

The user asked for visual improvements to everything. The app already has a
design system: Mason's "Pebble" dark and light themes (`ui/theme.py` tokens,
`ui/shell.py` cards, page headers and hubs, the Onest font, orange accent).
**Refine it, don't replace it.** The aims are calmer, more consistent and more
legible pages. No new colours outside `theme.tokens()`, no new fonts, no
behaviour changes, no copy rewrites beyond labels that read badly.

Audited at 1280×800, dark and light, as the treasurer and as a VP, on the
seeded sandbox (`sandbox_data/ais_fmd_sandbox.db`, served at
http://localhost:8502).

## Rules for every agent

- Edit only the files your brief owns. If you need a shared helper, put it in
  your report instead.
- Read colours from `theme.tokens()` at draw time, never module-level
  constants (`tests/test_dark_mode.py` enforces this). Check both themes.
- Keep every widget key, label a test relies on, and data value the same.
  Display-only changes.
- Run the tests for the files you touched, plus `tests/test_dark_mode.py`,
  `tests/test_theme.py`, `tests/test_ui_conventions.py` and
  `tests/test_views.py -k <your pages>`. Not the full suite.
- No git commands that change state.
- **Browser (optional).** Use the built-in browser tools
  (`mcp__Claude_Browser__*`) only in your **own** new tab (`tabs_create`, then
  `navigate` it to http://localhost:8502/<Page>). Never touch tabs `seed` or
  `tab-1`: the user and the coordinator are using them. Set your tab to
  1280×800 (`resize_window` with your `tabId`).
  - The main scroll container is `[data-testid=stMain]`.
  - Streamlit dims a page while it runs, so wait about 7s before judging.
  - Switch role from the profile menu (top right): "Signed in as"; Appearance
    has System, Light and Dark.
- Windows: never use `%-d` or `%-I` in strftime. Read files with
  `encoding="utf-8"`.

## Findings by area

### A. Shell, theme and charts

Owns `ui/theme.py`, `ui/shell.py`, `ui/charts.py`, `ui/committee_charts.py`
(shared by Events, Plan, My Plan and My Committee), `ui/appearance*`, `app.py`
(layout and CSS only) and `.streamlit/config.toml`.

1. **Sandbox banner.** It reads "SANDBOX — SANDBOX — local SQLite…" (doubled)
   and sits under a large empty band, about 100px under the nav. Make it one
   slim, quiet line and close the gap above it.
2. **Page header spacing.** On a hub page, a long subtitle wraps into the view
   switcher (Import & review: "…AI check look it / over." runs into the pills).
   Give the title, subtitle and switcher consistent rhythm and clean wrapping.
3. **Stale dimming.** While a script runs, Streamlit fades every element
   heavily. Pages here take several seconds, so the app looks greyed out much
   of the time. Soften it: stale elements stay readable (about 0.7 opacity, no
   blur), and a thin accent progress line at the top shows that it's working.
4. **Two tab styles.** `st.tabs` (underline: Treasury, Needs attention
   sub-tabs) and the segmented-pill hub switcher look unrelated. Restyle
   `st.tabs` to sit in the same family (pill or underline, but matching radius,
   weight and active colour).
5. **Tables.** `st.dataframe` and `st.data_editor` show the plain default grid.
   Set the dataframe theme (`config.toml` or CSS: header weight and colour,
   row hover, border colour from tokens, radius) so tables sit inside the card
   language. Glide grid limits apply, so do what config and CSS allow.
6. **Charts (`ui/charts.py`, plotly template in `theme.build_template`).**
   - Axis tick labels are small and low-contrast.
   - Rotated x labels collide (Home "Where the money went" waterfall: use
     horizontal bars, or wrap and abbreviate labels).
   - Gridlines should be quieter.
   - Annotation and series labels overlap ("Net by week").
   - Small sparkline charts clip their labels (Dues card on Home).
   - Make one legend, hover and margin convention across charts.
7. **Inputs.** Number inputs, selects and sliders should share heights,
   radius and label spacing. Give buttons and links consistent focus rings.
   Check hover states in both themes.

### B. Home

Owns `views/Home.py`, `views/Dashboard.py` and `ui/term_analysis.py`.
Home's charts come from `ui/charts.py` (owned by A): ask A in your report for
any chart change; don't edit it.

1. **Lopsided columns.** In the lower half, the left column (Committee
   budgets) ends early and leaves a tall blank area, while "Net by week" sits
   alone on the right. Rebalance the grid so the two columns end level.
2. **Dues card.** The pill truncates ("+$2,103.00 vs Fall 2025 at day 1…").
   Let it wrap, or shorten it ("+$2.1k vs Fall 2025").
3. **KPI row** ("This term in detail"). Check alignment, sparkline label
   clipping, and the accent card's contrast in light mode.
4. **Committee budgets bars.** Labels are tiny, and percentage plus amount
   text overlaps the bar end. Improve legibility.

### C. Dues

Owns `views/Dues.py`, `views/DuesHub.py`, `views/Roster.py`, and any `ui/*`
used only by them.

1. Tables (Payment amounts, Who has paid, Across semesters) look plain next
   to the KPI cards. Wrap them in cards with headings, right-align money, and
   format consistently.
2. "Across semesters" bars are heavy white blocks. Use a token colour, highlight
   the current term, and put the value label inside or after the bar.
3. Large empty gap between the Semester select and the KPI row while loading.

### D. Transactions

Owns `views/ImportStatement.py`, `views/Transactions.py`,
`views/ReviewQueue.py`, `views/TransactionsHub.py`, `ui/txn_display.py`,
`ui/inbox.py`, `ui/spend_review.py`, and `ui/flags.py`.

1. **All transactions.**
   - Committee shows as "5 - Membership". Show names only where the column
     is display-only. Where it is an editable select whose option strings are
     values, leave the options alone.
   - Event names arrive in ALL CAPS from the sheet ("REDNECK WEDDING COME ON
     NOW"). Display them in title case.
   - Amount colours for in and out should be subtle.
2. **Needs attention.** Two summary rows stack: three faded cards
   (Uncategorized / Disputed by VPs / AI check flags), then Awaiting review /
   Already categorized / Coverage. Merge them into one clear summary, with the
   sub-tabs styled like the rest.
3. **Import & review.** The stage stepper and upload card are fine. Tidy the
   spacing and the empty "Your statements" list state.

### E. Events

Owns `views/Events.py`, `views/EventPlan.py`, `views/EventCharges.py`,
`views/EventsHub.py`, `ui/calendar_grid.py`, `ui/plan_calendar.py`,
`ui/charge_map.py`, and `ui/clickable.py`.

1. **Calendar.** Large empty vertical gap (about 150px) between the filter
   row and the month pills, probably an empty component or placeholder.
   Remove it.
2. **Month grid.** Empty day cells are heavy blocks. Make empty days lighter,
   tint weekends, de-emphasise days outside the month, and keep today's ring.
   Chip titles truncate early. Allow two lines, or show the full title on hover
   with a tooltip.
3. **Plan.** Check that the budget bar, the suggestion cards and the legend
   align. The narrow-pane layout (about 1024px) should not squeeze the
   calendar. Stack the sidebar under the calendar below roughly 1100px.
4. **Charges.** Event cards bunch at the top of each week band. Fine, but
   align the card spacing with the charge boxes. Check the light theme and
   the line colours there.
5. **Titles.** Calendar notes such as "VP Apps Close" should look like notes,
   not events (muted and smaller).

### F. VP pages and the rest

Owns `ui/committee_panels.py`, `ui/plan_charts.py`, `views/Officer.py`,
`views/MyTransactions.py`, `views/MyPlan.py`,
`views/Planner.py`, `views/Treasury.py`, `views/SettingsHub.py`,
`views/AlertsHub.py`, `views/Reconciliation.py`, `views/AssistantHub.py`,
`views/Assistant.py`, `views/OfficerAccess.py`, `views/AuditLog.py`,
`views/DataQuality.py`, `views/Reports.py`, `views/Runbook.py`, and
`views/Reimbursements.py`.

1. **Treasury → Budgets.** A grid of bare number steppers. Add a running
   total against last term, align the inputs in a card, and show each
   committee's spent-so-far next to its budget.
2. **My Committee.** The three KPI cards are fine. The tinted cards' text
   contrast in light mode needs checking. The empty space under "Download
   committee report" should be filled or tightened.
3. **Planner.** Check slider label spacing, and stack or align the
   two-column blocks.
4. **Assistant, Settings, Alerts, Reconciliation.** Consistent headers,
   cards, empty states and spacing with the rest of the app.
