"""
Term analysis: the Dashboard's charts, as one function.

Home shows this under its "today" cards since 2026-11-08, when Home and
Dashboard were merged; Dashboard.py still renders it as a page of its own for
links and tests. Looks backward -- how a term was built and how it compares
with past terms:

  KPI cards             each figure at the same day of the last five terms
  Committee budgets     % used against % of term elapsed, all committees
  Where the money went  income by source -> spending by committee -> net
  Net by week           cumulative net against the last two equivalent terms

FINDING (comparisons). Deltas used to compare a part-finished term with the
whole of the previous term. They now compare against the equivalent term at
the same day (domain.pace).

Fixes kept from the rebuild:
  F11  expenses use inverse delta colouring
  F12  % spent guards division by zero
  F14  deltas are preformatted currency
"""

from __future__ import annotations

import streamlit as st

from ..config.categories import BUDGETED_COMMITTEE_IDS, committee_name
from ..domain import pace
from ..domain.money import format_currency
from ..domain import sponsorship as sponsorship_domain
from ..domain.terms import default_semester_index
from . import charts, shell, theme

# Where Home's "All committees" link and budget alerts jump to.
ANCHOR = "term-detail"

# Committee budgets and "Where the money went" share a row; one height keeps
# the two cards ending level. "Net by week" runs the full width beneath.
_PAIR_HEIGHT = 340


def _readout_column(figure, t) -> None:
    """
    Move each bar's "91% · $7,584 of $8,300" text out to an aligned column at the
    right edge. Straight after the bar it ran into the dashed "Term" mark and the
    100% line; in a column it never meets them, and it reads down like a table.
    """
    bars = figure.data[0]
    if not bars.text:
        return
    for name, text in zip(bars.y, bars.text):
        figure.add_annotation(
            x=1, xref="paper", y=name, yref="y", text=text, showarrow=False,
            xanchor="left", xshift=10, font=dict(color=t.INK_SOFT, size=13),
        )
    bars.update(text=None)
    figure.update_layout(margin=dict(l=8, r=190, t=28, b=8))
    figure.update_yaxes(tickfont=dict(color=t.INK, size=14))
    figure.update_xaxes(tickfont=dict(color=t.INK_SOFT, size=12))


def render(bundle, semesters: list[str], *, as_page: bool = False) -> None:
    """The analysis for `bundle`. `as_page` titles it "Dashboard"; otherwise it is a Home section."""
    t = theme.tokens()
    title_column, scope_column, term_column = st.columns([2.4, 1.2, 1], vertical_alignment="bottom")

    with term_column:
        selected_semester = st.selectbox(
            "Semester",
            semesters,
            index=default_semester_index(bundle.transactions, bundle.terms),
            key="dash_semester",
            label_visibility="collapsed",
        )

    committee_options = ["Organization"] + [committee_name(cid) for cid in BUDGETED_COMMITTEE_IDS]
    with scope_column:
        selected_committee = st.selectbox(
            "Scope", committee_options, key="dash_committee", label_visibility="collapsed"
        )
    committee_filter = None if selected_committee == "Organization" else selected_committee
    committee_id = next(
        (cid for cid in BUDGETED_COMMITTEE_IDS if committee_name(cid) == committee_filter), None
    )

    clock = pace.term_clock(bundle.terms, selected_semester)
    prior = pace.equivalent_prior(bundle.terms, selected_semester)

    with title_column:
        if clock is None:
            subtitle = selected_semester
        elif clock.finished:
            subtitle = f"{selected_semester}, whole term" + (f", against {prior}" if prior else "")
        else:
            subtitle = f"{selected_semester} at day {clock.day}" + (f", against {prior} at the same day" if prior else "")
        if as_page:
            shell.page_header("Dashboard", subtitle)
        else:
            shell.section_header("This term in detail", subtitle, anchor=ANCHOR)

    if clock is None:
        shell.empty_state(f"{selected_semester} has no dates", "Set them on Treasury → Manage Terms.")
        return

    # Committee scope narrows every figure on the page to that committee's rows.
    transactions = bundle.transactions
    budgets = bundle.budgets
    if committee_id is not None:
        transactions = transactions[transactions["budget_category"] == committee_id]
        budgets = budgets[budgets["committeeid"] == committee_id] if not budgets.empty else budgets

    # --- KPIs --------------------------------------------------------------------

    day = None if clock.finished else clock.day
    position = semesters.index(selected_semester)
    recent = semesters[: position + 1][-5:]
    history = pace.same_day_history(transactions, bundle.terms, recent + ([prior] if prior else []), day, budgets)
    now = history[selected_semester]
    then = history.get(prior) if prior else None


    def _series(field: str) -> list[float]:
        return [float(history[s][field] or 0.0) for s in recent]

    def _short(semester: str) -> str:
        # "Fall 2024" -> "F24", "Spring 2026" -> "S26"
        parts = semester.split()
        return f"{parts[0][0]}{parts[-1][-2:]}" if len(parts) >= 2 else semester[:4]

    labels = [_short(s) for s in recent]
    note = f"Same day of the last {len(recent)} terms" if len(recent) > 1 else None

    def _hover(field: str, percent: bool = False) -> list[str]:
        out = []
        for s in recent:
            value = history[s][field]
            text = "—" if value is None else (f"{value:.1f}%" if percent else format_currency(float(value)))
            out.append(f"{s}: {text}")
        return out

    def _bars(field: str, percent: bool = False) -> dict:
        return dict(bars=_series(field), bar_labels=labels, bar_hover=_hover(field, percent), bar_note=note)


    def _delta(field: str):
        return None if then is None else now[field] - then[field]


    net_column, income_column, expense_column, used_column = st.columns(4, gap="medium")
    with net_column, shell.card("net", order=1, hero=True):
        shell.metric(
            st, "Net this term", now["net"], delta=_delta("net"), color="#FFFFFF", **_bars("net"),
        )
    # Each KPI sits in a card so its mini bars sit inside it too; a bare metric
    # is its own small card and the bars would fall out below it.
    with income_column, shell.card("income", order=1):
        shell.metric(st, "Income", now["income"], delta=_delta("income"), **_bars("income"))
    with expense_column, shell.card("expenses", order=1):
        shell.metric(
            st, "Expenses", now["expenses"], delta=_delta("expenses"), inverse=True,  # F11
            **_bars("expenses"),
        )
    used_now = now["used"]
    used_then = then["used"] if then else None
    with used_column, shell.card("used", order=1):
        shell.metric(
            st,
            "Budget used",
            "—" if used_now is None else f"{used_now:.1f}%",
            delta=None if used_now is None or used_then is None else f"{used_now - used_then:+.1f} pts",
            inverse=True,
            currency=False,
            **_bars("used", percent=True),
        )
    if prior:
        shell.say(f"Deltas compare with {prior} at the same day of the term.", caption=True)

    # --- Sponsorship goal (M20), condensed ---------------------------------------
    #
    # One committee's ledger line, not an org-wide figure like the KPIs above, so
    # it is a caption-plus-bar note rather than a card of its own. The goal-vs-raised
    # history per semester lives on the Treasury page's "Sponsorship history".

    sponsorship_summary = sponsorship_domain.summarize(
        bundle.transactions, bundle.terms, selected_semester
    )
    if sponsorship_summary.goal is None:
        shell.say(
            f"Sponsorship raised this term: **${sponsorship_summary.raised:,.2f}** "
            "— no goal set. Set one on the Treasury page (Terms tab).",
            caption=True,
        )
    else:
        shell.say(
            f"Sponsorship: **${sponsorship_summary.raised:,.2f}** of "
            f"${sponsorship_summary.goal:,.2f} goal — "
            f"**{sponsorship_summary.percent_of_goal:.0f}%**",
            caption=True,
        )
        st.progress(min(sponsorship_summary.percent_of_goal / 100, 1.0))

    # --- Committee budgets -------------------------------------------------------

    budget_column, flow_column = st.columns([1.35, 1], gap="medium")

    with budget_column, shell.card("budgets", order=2):
        committees = pace.committee_pace(transactions, budgets, bundle.terms, clock)
        shell.heading(
            "Committee budgets",
            shell.legend([("Over", t.OVER), ("85%+", t.APPROACHING), ("On track", t.ON_TRACK)]),
        )
        if committees.empty:
            shell.empty_state(
                "No budget data for this selection",
                "Set committee budgets for this term on the Treasury page.",
            )
        else:
            figure = charts.budget_health(committees, clock)
            figure.update_layout(height=_PAIR_HEIGHT)  # level with "Where the money went"
            _readout_column(figure, t)
            shell.chart(figure, key="dash_budgets", reveal="left")

    # --- Where the money went ----------------------------------------------------

    with flow_column:
        with shell.card("flow", order=3):
            steps = pace.flow_steps(bundle.transactions, bundle.terms, selected_semester, committee_id=committee_id)
            shell.heading("Where the money went")
            figure = charts.flow_waterfall(steps)
            figure.update_layout(height=_PAIR_HEIGHT)
            shell.chart(figure, key="dash_flow", reveal="up")

    # --- Net by week ---------------------------------------------------------

    with shell.card("history", order=4):
        lines = [(selected_semester, pace.cumulative_by_day(
            transactions, bundle.terms, selected_semester, through_day=day
        ))]
        earlier = prior
        while earlier and len(lines) < 3:
            lines.append((earlier, pace.cumulative_by_day(transactions, bundle.terms, earlier)))
            earlier = pace.equivalent_prior(bundle.terms, earlier)
        shell.heading(
            "Net by week",
            shell.legend([(label, color) for (label, _), color in zip(lines, [t.INK, *t.HISTORY])]),
        )
        shell.chart(charts.net_by_week(lines, clock), key="dash_net", reveal="left")

    # The table sits below the charts, not inside the budgets card, so the pair of cards stay the same height.
    if not committees.empty:
        with st.expander("Committee budgets table"):
            table = committees.rename(
                columns={"Committee_Name": "Committee", "Remaining": "Left"}
            )[["Committee", "Used", "Budget", "Spent", "Left", "Runs out"]]
            shell.dataframe(
                table,
                column_config={
                    "Used": st.column_config.ProgressColumn("Used", format="%.0f%%", min_value=0, max_value=100),
                    "Budget": st.column_config.NumberColumn(format="dollar"),
                    "Spent": st.column_config.NumberColumn(format="dollar"),
                    "Left": st.column_config.NumberColumn(format="dollar"),
                    "Runs out": st.column_config.DateColumn(format="MMM D"),
                },
            )
